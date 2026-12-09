import base64
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
import uvicorn

from controller.AudioSynthController import AudioSynthController
from controller.CommandController import CommandController
from controller.SensorySynchController import (
    VALID_EFFECTS,
    VALID_MODULES,
    VALID_PRESETS,
    SensorySynchController,
)
from controller.XMLController import XMLController
from fastapi.responses import FileResponse, StreamingResponse
from dotenv import load_dotenv
from config.helpers.ConfigHelper import ConfigHelper
import time
import asyncio
import os

dotenv_path = Path('config/.env')
load_dotenv(dotenv_path=dotenv_path)
app = FastAPI()

#rotear a chamada de envio do xml

@app.post("/update-xml")
async def update_xml(data: dict):
    print(f"Received XML: {data['xml_data']}")
    print(f"Properties: {data['new_data']}")

    controller = XMLController(data['xml_data'])
    controller.add_property(data['new_data'], data['scene_id'])
    data = {
        "xml_data": controller.get_xml_data(),
        "json": controller.get_xml_dict()
    }
    return {
        "message": "XML updated successfully",
        "json": data
    }
#receber comando de voz e realizar a conversão para texto, chamar o agente e atualizar o xml
@app.post("/transcribe-audio")
async def transcribe_audio(file: UploadFile = File(...)):
    controller = CommandController(ConfigHelper())
    return await controller.transcribe_audio(file)

@app.post("/process-command")
async def process_command(scene_id: str = Form(...),xml_data: str = Form(...), file: UploadFile = File(...)):
    try:
        print(f"Received XML: {xml_data}")
        #scene_id = data["scene_id"]
        controller = CommandController(ConfigHelper())
        xml_controller = XMLController(xml_data)
        command = await controller.transcribe_audio(file)
        res, audio_response = await controller.process_command(command['text'], xml_controller,scene_id)
        # Se 'audio_source' for um async generator, consuma os bytes dele
        audio_bytes = b""

        # Verifica se o que voltou é de fato uma StreamingResponse (ou objeto similar com body_iterator)
        if hasattr(audio_response, "body_iterator"):
            # O iterador pode ser assíncrono ou síncrono dependendo de como o TTS foi gerado
            if hasattr(audio_response.body_iterator, "__anext__"):
                async for chunk in audio_response.body_iterator:
                    audio_bytes += chunk
            else:
                for chunk in audio_response.body_iterator:
                    audio_bytes += chunk
        elif isinstance(audio_response, bytes):
            audio_bytes = audio_response
        else:
            # Fallback caso seja um arquivo ou outro tipo de stream bruto
            audio_bytes = audio_response.read()

        # Converte os bytes coletados para string Base64
        audio_base64 = base64.b64encode(audio_bytes).decode('utf-8')
        res["audio"] = audio_base64
        return {
            'response': res,
        }
    except Exception as e:
        return {"error": str(e)}
@app.get("/to-speech")
async def to_speech(
    text: str = Query(..., description="The text to convert to speech"),
    voice: str = Query("pf_dora", description="Voice profile to use (e.g.,pf_dora, af_bella, am_adam)")
):
    controller = AudioSynthController()
    def audio_streamer():
        for chunk in controller.generate_audio_chunks(text, voice):
            yield chunk

    return StreamingResponse(audio_streamer(), media_type="audio/wav")
def _decode_video_base64(data: dict) -> tuple[bytes, str | None]:
    video_data = data.get("video")
    if not isinstance(video_data, str) or not video_data:
        raise HTTPException(status_code=400, detail="Informe 'video_name' (vídeo no servidor) ou 'video' (base64)")

    mime_type = data.get("mime_type")
    if video_data.startswith("data:"):
        header, _, encoded = video_data.partition(",")
        if not encoded:
            raise HTTPException(status_code=400, detail="Formato de data URL inválido em 'video'")
        if not mime_type and ":" in header and ";" in header:
            mime_type = header.split(":", 1)[1].split(";", 1)[0]
        video_data = encoded

    try:
        return base64.b64decode(video_data, validate=True), mime_type
    except Exception:
        raise HTTPException(status_code=400, detail="Campo 'video' não é um base64 válido")


async def _start_analysis(controller: SensorySynchController, data: dict) -> dict:
    """Envia o vídeo ao SensorySynch360 por nome (pasta do servidor) ou base64."""
    video_name = data.get("video_name")
    if video_name:
        video_path = controller.resolve_video(video_name)
        return await controller.upload_video(
            video_path=str(video_path),
            modules=data.get("modules"),
            user_id=data.get("user_id"),
            mime_type=data.get("mime_type"),
            video_name=video_name,
        )
    video_bytes, mime_type = _decode_video_base64(data)
    return await controller.upload_video(
        video_bytes=video_bytes,
        modules=data.get("modules"),
        user_id=data.get("user_id"),
        mime_type=mime_type,
    )


# ----------------------------------------------------------------------
# Autoria semiautomática em etapas, como no editor web do SensorySynch360:
# vídeo -> módulos -> labels -> associação label/efeito -> MultiSEL
# ----------------------------------------------------------------------

@app.get("/videos")
async def list_videos():
    controller = SensorySynchController(ConfigHelper())
    return {"videos": controller.list_videos()}


@app.get("/videos/{video_name:path}")
async def download_video(
    video_name: str,
    playable: bool = Query(False, description="Converte para MP4 H.264 que o Quest toca (com cache)"),
):
    """Devolve o arquivo de um vídeo da pasta SENSORYSYNCH_VIDEO_DIR.

    O AMUSEVR baixa o vídeo analisado para o dispositivo antes da
    pré-visualização, já que o player só toca arquivos locais. Com
    playable=true a resposta é sempre um MP4 que o Quest consegue tocar
    (a primeira chamada de um vídeo incompatível espera a conversão).
    """
    controller = SensorySynchController(ConfigHelper())
    if playable:
        path = await controller.playable_video(video_name)
        return FileResponse(path, media_type="video/mp4", filename=Path(video_name).stem + ".mp4")
    path = controller.resolve_video(video_name)
    return FileResponse(path, filename=path.name)


@app.put("/videos/{video_name}")
async def upload_video(video_name: str, request: Request):
    """Recebe um vídeo (corpo = bytes do arquivo) na pasta SENSORYSYNCH_VIDEO_DIR.

    O AMUSEVR usa para analisar o Video360 carregado na edição: envia o arquivo
    local e depois chama /analyze com o video_name devolvido aqui.
    """
    controller = SensorySynchController(ConfigHelper())
    return await controller.save_video(video_name, request.stream())


@app.post("/analyze")
async def analyze(data: dict = Body(...)):
    """Dispara a análise e devolve o job_uid na hora (não espera os módulos)."""
    controller = SensorySynchController(ConfigHelper())
    res = await _start_analysis(controller, data)
    job_uid = res.get("job_uid")
    if not job_uid:
        raise HTTPException(status_code=502, detail="SensorySynch360 não devolveu job_uid")
    return {
        "job_uid": job_uid,
        "video_name": data.get("video_name"),
        "modules": data.get("modules") or VALID_MODULES,
    }


@app.get("/analyze/{job_uid}/status")
async def analyze_status(job_uid: str):
    controller = SensorySynchController(ConfigHelper())
    raw = await controller.get_modules_status(job_uid)
    return controller.summarize_status(job_uid, raw)


@app.get("/analyze/{job_uid}/labels")
async def analyze_labels(
    job_uid: str,
    include_images: bool = Query(False, description="Inclui uma imagem de exemplo (base64) por label"),
):
    controller = SensorySynchController(ConfigHelper())
    raw = await controller.get_finished_job(job_uid)
    return {
        "job_uid": job_uid,
        "effects": VALID_EFFECTS,
        "presets": VALID_PRESETS,
        "modules": controller.extract_labels(raw, include_images=include_images),
    }


@app.post("/analyze/{job_uid}/effects")
async def analyze_effects(job_uid: str, data: dict = Body(...)):
    """Gera os efeitos a partir das associações label -> efeito escolhidas pelo usuário.

    Corpo:
    {
      "associations": [
        {"module": "sunLocalization", "label": "sun", "effect": "Heat", "intensity": 70, "propagation": 2},
        {"module": "sceneUnderstanding", "label": "pizza", "effect": "Aroma", "intensity": 40,
         "opts": {"aromaType": "pizza"}}
      ],
      "preset": "base",          (opcional, ver VALID_PRESETS)
      "scene_id": "scene 1",     (opcional)
      "video_src": "video.mp4",  (opcional; padrão: video_name do /analyze)
      "origin": {"x": 0, "y": 1.134, "z": 0}  (opcional; posição dos olhos do usuário na cena,
                                              centro da esfera dos efeitos)
    }
    """
    preset = data.get("preset") or "base"
    origin = SensorySynchController.parse_origin(data.get("origin"))
    if preset not in VALID_PRESETS:
        raise HTTPException(status_code=400, detail=f"preset inválido (use {', '.join(VALID_PRESETS)})")

    controller = SensorySynchController(ConfigHelper())
    raw = await controller.get_finished_job(job_uid)
    labels2effect = controller.build_labels2effect(data.get("associations"), raw)
    effects = await controller.labels_to_effects(raw, labels2effect, preset)

    summary = controller.summarize_status(job_uid, raw)
    video_src = data.get("video_src") or summary["video_name"] or "video.mp4"
    xml_data, warnings, amusevr_effects = controller.effects_to_xml(
        effects, video_src, data.get("scene_id") or "scene 1", raw_status=raw, origin=origin
    )
    return {
        "job_uid": job_uid,
        "effects": effects,
        "amusevr_effects": amusevr_effects,
        "warnings": warnings,
        "xml_data": xml_data,
    }


@app.post("/suggest-effects")
async def suggest_effects(data: dict = Body(...)):
    """Fluxo antigo em uma chamada só: envia, espera os módulos e converte sem associação label -> efeito.

    Preferir /analyze + /analyze/{job_uid}/status + /labels + /effects.
    """
    controller = SensorySynchController(ConfigHelper())
    res = await _start_analysis(controller, data)
    job_uid = res.get("job_uid")
    print(f"Job UID: {job_uid}")

    get_modules_status = {}
    max_tentativas = int(os.getenv("MAX_ATTEMPTS", "30"))  # Ex: 30 * 10s = 5 minutos máximo de espera

    for tentativa in range(max_tentativas):
        get_modules_status = await controller.get_modules_status(job_uid=job_uid)
        summary = controller.summarize_status(job_uid, get_modules_status)
        print(f"[{tentativa + 1}/{max_tentativas}] Modules: {[(m['module'], m['status']) for m in summary['modules']]}")
        if summary["error"]:
            raise HTTPException(status_code=422, detail=f"Módulos com erro: {', '.join(summary['failed_modules'])}")
        if summary["finished"]:
            break
        await asyncio.sleep(10)  # Não bloqueia o event loop do FastAPI
    else:
        raise HTTPException(status_code=504, detail="Tempo limite excedido aguardando processamento dos módulos")

    return {
        "response": res,
        "modules_status": get_modules_status,
        "xml_data": controller.parse_to_xml(get_modules_status)
    }


@app.get("/get-modules-status")
async def get_modules_status(
    job_uid: str = Query(..., description="job_uid retornado por /analyze ou /suggest-effects")
):
    controller = SensorySynchController(ConfigHelper())
    return await controller.get_modules_status(job_uid=job_uid)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)