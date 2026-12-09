import asyncio
import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import requests
from fastapi import HTTPException

from config.helpers.ConfigHelper import ConfigHelper
from adapters.SensorySyncToMultiSel import MultiSelParser

VALID_MODULES = [
    "effectLocalization",
    "fireLocalization",
    "sunLocalization",
    "sceneUnderstanding",
]

# Efeitos que o editor web do SensorySynch360 oferece na etapa label -> efeito
VALID_EFFECTS = ["Heat", "Cold", "Wind", "Aroma", "Light", "Vibration"]

# Presets de filtro/combinação de pipeline/inference/map.py (filter_combine_rules)
VALID_PRESETS = [
    "base",
    "remove_aroma_if_wind_direction",
    "reduce_heat_by_cold",
    "apply_average_intensity",
]

VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".mkv"}

# Vídeo "tocável" no Quest (VideoPlayer do Unity no Android usa o decodificador
# do aparelho): MP4 com H.264 8-bit 4:2:0 e no máximo 4096 px no lado maior.
# Fora disso o /videos/{nome}?playable=true converte com ffmpeg e guarda em cache.
PLAYABLE_MAX_SIDE = 4096
PLAYABLE_CACHE_DIR = Path(
    os.environ.get("AMUSEVR_PLAYABLE_DIR")
    or Path(__file__).resolve().parent.parent / "cache" / "playable"
)
_CONVERT_LOCKS: dict[str, asyncio.Lock] = {}


def _ffmpeg_exe() -> str:
    """ffmpeg do sistema, se houver; senão o binário estático do pacote imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="ffmpeg não disponível no servidor (instale ffmpeg ou o pacote imageio-ffmpeg)",
        )


def _probe_video(ffmpeg: str, path: Path) -> dict:
    """Codec, formato de pixel e resolução do primeiro stream de vídeo (lidos do 'ffmpeg -i')."""
    proc = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)],
                          capture_output=True, text=True, errors="replace")
    for line in proc.stderr.splitlines():
        if "Video:" not in line:
            continue
        codec = re.search(r"Video: (\w+)", line)
        size = re.search(r", (\d{2,5})x(\d{2,5})", line)
        if not codec or not size:
            continue
        return {
            "codec": codec.group(1),
            "yuv420p": re.search(r"\byuv420p\b(?!1)", line) is not None,
            "width": int(size.group(1)),
            "height": int(size.group(2)),
        }
    return {}


def _is_quest_playable(path: Path, probe: dict) -> bool:
    return (
        path.suffix.lower() == ".mp4"
        and probe.get("codec") == "h264"
        and probe.get("yuv420p", False)
        and max(probe.get("width", 0), probe.get("height", 0)) <= PLAYABLE_MAX_SIDE
    )


# Metadados dos jobs disparados por esta API (o SensorySynch360 não guarda o nome do vídeo).
_JOBS: dict[str, dict] = {}

# O SensorySynch360 guarda o resultado dos módulos no Redis por só 180 s
# (pipeline/rmq-consumer/rmq.py). Para o autor poder editar com calma, cada job
# fica salvo em JOBS_DIR/<job_uid>.json: os metadados na criação e o status
# completo assim que termina. Daí em diante o status vem do disco.
JOBS_DIR = Path(
    os.environ.get("AMUSEVR_JOBS_DIR")
    or Path(__file__).resolve().parent.parent / "cache" / "jobs"
)
JOB_WATCH_SECONDS = 3
JOB_WATCH_LIMIT_SECONDS = 4 * 60 * 60
_JOB_UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_WATCHERS: set = set()


def _job_path(job_uid: str) -> Path | None:
    return JOBS_DIR / f"{job_uid}.json" if _JOB_UID_RE.match(job_uid or "") else None


def _load_job(job_uid: str) -> dict:
    path = _job_path(job_uid)
    if path is None or not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_job(job_uid: str, data: dict) -> None:
    path = _job_path(job_uid)
    if path is None:
        return
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    partial.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    partial.replace(path)


def _job_meta(job_uid: str) -> dict:
    return _JOBS.get(job_uid) or _load_job(job_uid)


def _is_final(raw: dict, expected_modules=None) -> bool:
    """Todos os módulos com resposta, ou algum com erro: o resultado não muda mais.

    expected_modules: os módulos pedidos no /analyze; enquanto algum ainda não
    aparece no status, o job não está completo (não salva um resultado parcial).
    """
    if not raw:
        return False
    if expected_modules and any(module not in raw for module in expected_modules):
        return False
    statuses = [data if isinstance(data, dict) else {} for data in raw.values()]
    if any(str(d.get("status")) in ("error", "crashed") for d in statuses):
        return True
    return all(d.get("response") is not None for d in statuses)


class SensorySynchController:

    def __init__(self, config: ConfigHelper):
        self.config = config
        env_tuple = (self.config.sensorysynch_api_url, self.config.sensorysynch_api_port)
        self.base_url = "http://" + ":".join(env_tuple)
        self.video_dir = Path(config.sensorysynch_video_dir).resolve() if config.sensorysynch_video_dir else None

    # ------------------------------------------------------------------
    # Vídeos já presentes no servidor
    # ------------------------------------------------------------------

    def _require_video_dir(self) -> Path:
        if not self.video_dir or not self.video_dir.is_dir():
            raise HTTPException(
                status_code=503,
                detail="SENSORYSYNCH_VIDEO_DIR não configurado ou inexistente no servidor",
            )
        return self.video_dir

    def list_videos(self) -> list[dict]:
        root = self._require_video_dir()
        videos = []
        for path in sorted(root.rglob("*")):
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
                videos.append({
                    "name": path.relative_to(root).as_posix(),
                    "size_bytes": path.stat().st_size,
                })
        return videos

    async def save_video(self, video_name: str, chunks) -> dict:
        """Grava na pasta de vídeos um arquivo recebido em partes (ex.: request.stream()).

        Usado pelo AMUSEVR para enviar o Video360 carregado na edição. Grava em
        "<nome>.part" e só renomeia no fim, para um envio interrompido não aparecer
        em /videos. Um vídeo com o mesmo nome é substituído.
        """
        root = self._require_video_dir()
        name = Path(video_name).name
        if not name or name != video_name or name.startswith("."):
            raise HTTPException(status_code=400, detail="Nome de vídeo inválido (use só o nome do arquivo)")
        if Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail="Formato não suportado: use " + ", ".join(sorted(VIDEO_EXTENSIONS)),
            )

        target = root / name
        partial = root / (name + ".part")
        size = 0
        try:
            with open(partial, "wb") as handle:
                async for chunk in chunks:
                    if chunk:
                        handle.write(chunk)
                        size += len(chunk)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        if size == 0:
            partial.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="Arquivo de vídeo vazio")
        partial.replace(target)
        return {"name": name, "size_bytes": size}

    async def playable_video(self, video_name: str) -> Path:
        """Caminho de uma versão do vídeo que o Quest consegue tocar.

        Se o original já é compatível, devolve o próprio arquivo. Senão converte
        para MP4 H.264 (até 4096 px, áudio AAC estéreo) e guarda em
        PLAYABLE_CACHE_DIR, com chave pelo nome, tamanho e data do original:
        a conversão só roda de novo se o vídeo mudar.
        """
        source = self.resolve_video(video_name)
        ffmpeg = _ffmpeg_exe()
        probe = await asyncio.to_thread(_probe_video, ffmpeg, source)
        if _is_quest_playable(source, probe):
            return source

        stat = source.stat()
        key_text = f"{source.relative_to(self.video_dir).as_posix()}|{stat.st_size}|{stat.st_mtime_ns}"
        key = hashlib.sha1(key_text.encode("utf-8")).hexdigest()[:16]
        PLAYABLE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = PLAYABLE_CACHE_DIR / f"{key}.mp4"
        if target.is_file():
            return target

        lock = _CONVERT_LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            if target.is_file():
                return target
            partial = PLAYABLE_CACHE_DIR / f"{key}.part.mp4"
            limit = PLAYABLE_MAX_SIDE
            command = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(source),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-vf", (f"scale='min(iw,{limit})':'min(ih,{limit})'"
                        ":force_original_aspect_ratio=decrease:force_divisible_by=2"),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-pix_fmt", "yuv420p", "-profile:v", "high",
                "-c:a", "aac", "-b:a", "160k", "-ac", "2",
                "-movflags", "+faststart",
                str(partial),
            ]
            started = time.time()
            process = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, stderr = await process.communicate()
            if process.returncode != 0:
                partial.unlink(missing_ok=True)
                tail = stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
                raise HTTPException(status_code=500,
                                    detail="Falha ao converter o vídeo: " + " | ".join(tail))
            partial.replace(target)
            print(f"[playable] {video_name} -> {target.name} ({probe}) em {time.time() - started:.0f}s")
        return target

    def resolve_video(self, video_name: str) -> Path:
        root = self._require_video_dir()
        path = (root / video_name).resolve()
        if not path.is_relative_to(root):
            raise HTTPException(status_code=400, detail="video_name fora da pasta de vídeos")
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
            raise HTTPException(status_code=404, detail=f"Vídeo não encontrado: {video_name}")
        return path

    # ------------------------------------------------------------------
    # Chamadas ao SensorySynch360
    # ------------------------------------------------------------------

    def build_payload(self, video_path: str = None, video_bytes: bytes = None,
                      modules: list[str] = None, user_id: str = None,
                      mime_type: str = None) -> dict:
        selected_modules = modules if modules else VALID_MODULES
        invalid_modules = [module for module in selected_modules if module not in VALID_MODULES]
        if invalid_modules:
            raise HTTPException(status_code=400, detail=f"Módulos inválidos: {', '.join(invalid_modules)}")

        if video_path:
            mime = mime_type or mimetypes.guess_type(str(video_path))[0] or "video/mp4"
            try:
                with open(video_path, "rb") as handle:
                    video_bytes = handle.read()
            except OSError as e:
                raise HTTPException(status_code=400, detail=f"Erro ao ler o vídeo: {e}")
        elif video_bytes:
            mime = mime_type or "video/mp4"
        else:
            raise HTTPException(status_code=400, detail="Informe video_path ou video_bytes")

        payload = {
            "video": "data:%s;base64,%s" % (mime, base64.b64encode(video_bytes).decode("ascii")),
            "modules": selected_modules,
        }
        if user_id:
            payload["user_id"] = user_id
        return payload

    def _request(self, method: str, route: str, timeout: int, **kwargs):
        try:
            response = requests.request(
                method,
                self.base_url + route,
                headers={"Accept": "application/json"},
                timeout=timeout,
                **kwargs,
            )
            response.raise_for_status()
            data = response.json()
        except requests.exceptions.RequestException as e:
            raise HTTPException(status_code=503, detail=f"Erro de comunicação com o SensorySynch360: {e}")
        except ValueError as e:
            raise HTTPException(status_code=502, detail=f"Resposta inválida do SensorySynch360: {e}")
        # O Flask do SensorySynch360 responde erros de validação com 200 + {"error": ...}
        if isinstance(data, dict) and "error" in data:
            raise HTTPException(status_code=400, detail=f"SensorySynch360: {data['error']}")
        return data

    async def upload_video(self, video_path: str = None, video_bytes: bytes = None,
                           modules: list[str] = None, user_id: str = None,
                           mime_type: str = None, video_name: str = None) -> dict:
        payload = self.build_payload(video_path, video_bytes, modules, user_id, mime_type)
        # requests é síncrono: roda numa thread para não travar o event loop do FastAPI
        res = await asyncio.to_thread(self._request, "POST", "/api/upload_video", 600, json=payload)
        job_uid = res.get("job_uid")
        if job_uid:
            meta = {
                "job_uid": job_uid,
                "video_name": video_name or (Path(video_path).name if video_path else None),
                "modules": payload["modules"],
                "created_at": time.time(),
            }
            _JOBS[job_uid] = meta
            await asyncio.to_thread(_save_job, job_uid, meta)
            # Guarda o resultado mesmo que ninguém consulte o status quando terminar
            task = asyncio.create_task(self._watch_job(job_uid))
            _WATCHERS.add(task)
            task.add_done_callback(_WATCHERS.discard)
        return res

    async def get_modules_status(self, job_uid: str) -> dict:
        """Status do job: do disco se já terminou, senão do SensorySynch360 (e salva ao terminar)."""
        stored = await asyncio.to_thread(_load_job, job_uid)
        if stored.get("raw_status"):
            return stored["raw_status"]
        raw = await asyncio.to_thread(
            self._request, "GET", "/api/get_modules_status", 30, params={"user_id": job_uid}
        )
        meta = stored or _JOBS.get(job_uid) or {"job_uid": job_uid}
        if _is_final(raw, meta.get("modules")):
            record = dict(meta)
            record["raw_status"] = raw
            record["finished_at"] = time.time()
            await asyncio.to_thread(_save_job, job_uid, record)
        return raw

    async def _watch_job(self, job_uid: str) -> None:
        started = time.time()
        while time.time() - started < JOB_WATCH_LIMIT_SECONDS:
            await asyncio.sleep(JOB_WATCH_SECONDS)
            try:
                raw = await self.get_modules_status(job_uid)
            except Exception as e:  # SensorySynch360 fora do ar por um instante: tenta de novo
                print(f"[jobs] {job_uid}: falha ao consultar status ({e})")
                continue
            if _load_job(job_uid).get("raw_status"):
                print(f"[jobs] {job_uid}: resultado salvo em {JOBS_DIR}")
                return
        print(f"[jobs] {job_uid}: desisti de acompanhar após {JOB_WATCH_LIMIT_SECONDS} s")

    async def get_finished_job(self, job_uid: str) -> dict:
        """Status bruto do job; erro se o job não existe, falhou ou ainda está rodando."""
        raw = await self.get_modules_status(job_uid)
        summary = self.summarize_status(job_uid, raw)
        if summary["error"]:
            raise HTTPException(status_code=422, detail=f"Módulos com erro: {', '.join(summary['failed_modules'])}")
        if not summary["finished"]:
            raise HTTPException(status_code=409, detail="Análise ainda em andamento")
        return raw

    async def labels_to_effects(self, raw_status: dict, labels2effect: dict, preset: str | None) -> list:
        labels = {module: raw_status[module]["response"] for module in labels2effect}
        body = {
            "labels": labels,
            "labels2effectDict": labels2effect,
            "select-filter-combine-preset": preset,
        }
        return await asyncio.to_thread(self._request, "POST", "/api/labels_2_sensory_effects", 120, json=body)

    # ------------------------------------------------------------------
    # Formatação para o Unity (listas em vez de dicionários)
    # ------------------------------------------------------------------

    @staticmethod
    def summarize_status(job_uid: str, raw: dict) -> dict:
        if not raw:
            raise HTTPException(
                status_code=404,
                detail=f"Job não encontrado: {job_uid} (o resultado expirou no SensorySynch360 "
                       "antes de ser salvo; analise o vídeo de novo)",
            )
        modules = []
        for name, data in raw.items():
            data = data if isinstance(data, dict) else {}
            status = str(data.get("status"))
            try:
                progress = float(status)
            except ValueError:
                progress = None
            modules.append({
                "module": name,
                "status": status,
                "progress": progress,
                "done": data.get("response") is not None,
            })
        failed = [m["module"] for m in modules if m["status"] == "error"]
        job = _job_meta(job_uid)
        return {
            "job_uid": job_uid,
            "video_name": job.get("video_name"),
            # Mesmo critério do editor web: todos os módulos com response preenchida
            "finished": all(m["done"] for m in modules),
            "error": bool(failed),
            "failed_modules": failed,
            "modules": modules,
        }

    @staticmethod
    def extract_labels(raw: dict, include_images: bool = False) -> list[dict]:
        """Labels únicos por módulo, como o extractLabels() do editor web."""
        result = []
        for module, data in raw.items():
            response = (data or {}).get("response") if isinstance(data, dict) else None
            if not isinstance(response, dict):
                continue
            labels: dict[str, dict] = {}
            for second in sorted(response, key=float):
                for item in response[second] or []:
                    if isinstance(item, dict):
                        if not item:
                            continue
                        name = next(iter(item))
                        payload = item[name] if isinstance(item[name], dict) else {}
                    else:
                        # sceneUnderstanding devolve só strings
                        name, payload = str(item), {}
                    entry = labels.setdefault(name, {
                        "name": name,
                        "count": 0,
                        "seconds": [],
                        "localized": "centerPoint" in payload,
                    })
                    entry["count"] += 1
                    sec = float(second)
                    if not entry["seconds"] or entry["seconds"][-1] != sec:
                        entry["seconds"].append(sec)
                    if include_images and "sample_image" in payload and "sample_image" not in entry:
                        entry["sample_image"] = payload["sample_image"]
            for entry in labels.values():
                entry["first_seen"] = entry["seconds"][0]
                entry["last_seen"] = entry["seconds"][-1]
            result.append({
                "module": module,
                "labels": sorted(labels.values(), key=lambda e: (-e["count"], e["name"])),
            })
        return result

    @staticmethod
    def build_labels2effect(associations: list[dict], raw: dict) -> dict:
        """[{module, label, effect, intensity, propagation, opts}] -> labels2effectDict do SensorySynch360."""
        if not isinstance(associations, list) or not associations:
            raise HTTPException(status_code=400, detail="Campo 'associations' (lista) é obrigatório")
        known = {
            entry["module"]: {label["name"] for label in entry["labels"]}
            for entry in SensorySynchController.extract_labels(raw)
        }
        result: dict = {}
        for i, assoc in enumerate(associations):
            if not isinstance(assoc, dict):
                raise HTTPException(status_code=400, detail=f"associations[{i}] deve ser um objeto")
            module, label, effect = assoc.get("module"), assoc.get("label"), assoc.get("effect")
            if module not in known:
                raise HTTPException(status_code=400, detail=f"associations[{i}]: módulo '{module}' não está no job")
            if label not in known[module]:
                raise HTTPException(status_code=400, detail=f"associations[{i}]: label '{label}' não encontrado em {module}")
            if effect not in VALID_EFFECTS:
                raise HTTPException(
                    status_code=400,
                    detail=f"associations[{i}]: efeito '{effect}' inválido (use {', '.join(VALID_EFFECTS)})",
                )
            params = {}
            if assoc.get("intensity") is not None:
                params["intensity"] = str(assoc["intensity"])
            if assoc.get("propagation"):
                params["propagation"] = float(assoc["propagation"])
            if assoc.get("opts"):
                params["opts"] = assoc["opts"]
            result.setdefault(module, {}).setdefault(effect, {})[label] = params
        return result

    # ------------------------------------------------------------------
    # MultiSEL
    # ------------------------------------------------------------------

    def _parser(self, scene_id: str = "scene 1", origin=None) -> MultiSelParser:
        return MultiSelParser(
            project_id="Project-1",
            title="MultiSEL for AMUSE VR",
            author=getattr(self.config, "author", "") or "",
            year=str(getattr(self.config, "year", "") or ""),
            scene_id=scene_id,
            origin=origin or (0.0, 0.0, 0.0),
        )

    @staticmethod
    def parse_origin(raw) -> tuple[float, float, float]:
        """{"x":..,"y":..,"z":..} do Unity (posição dos olhos do usuário); ausente = (0, 0, 0)."""
        if raw in (None, ""):
            return (0.0, 0.0, 0.0)
        try:
            return (float(raw["x"]), float(raw["y"]), float(raw["z"]))
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=400, detail='origin inválido (use {"x": 0, "y": 1.2, "z": 0})')

    def effects_to_xml(self, effects: list, video_src: str, scene_id: str = "scene 1",
                       raw_status: dict | None = None,
                       origin=None) -> tuple[str, list[str], list[dict]]:
        """Converte a timeline do SensorySynch360 em MultiSEL e na lista amusevr_effects (formato do Unity)."""
        parser = self._parser(scene_id, origin)
        xml = parser.convert(effects, video_src=video_src)
        origins = self._label_index(raw_status or {})
        amusevr_effects = []
        for eff in parser.parsed:
            module, label = self._effect_origin(eff["source"], origins)
            amusevr_effects.append({
                # Tipo usado pelo SerializerManager/Presentation do AMUSEVR (SEHEAT, SESCENT, ...)
                "type": "SE" + eff["type_name"].replace("Type", "").upper(),
                "multisel_type": eff["type_name"],
                "module": module,
                "label": label,
                "start": int(eff["start"]),
                "duration": int(eff["duration"]),
                "x": eff["x"],
                "y": eff["y"],
                "z": eff["z"],
                "intensity": eff["intensity"],
                "ambient": bool(eff["source"].get("isAmbient")),
                "scent": eff["extra"].get("scent") if eff["type_name"] == "ScentType" else None,
                "color": eff["extra"].get("color"),
            })
        return xml, parser.warnings, amusevr_effects

    @staticmethod
    def _label_index(raw: dict) -> dict:
        """(segundo, lat, lon) -> (módulo, label), para descobrir de que label veio cada efeito localizado."""
        index = {}
        for module, data in raw.items():
            response = data.get("response") if isinstance(data, dict) else None
            if not isinstance(response, dict):
                continue
            for second, items in response.items():
                for item in items or []:
                    if not isinstance(item, dict) or not item:
                        if isinstance(item, str):
                            index.setdefault(("ambient", item), (module, item))
                        continue
                    name = next(iter(item))
                    center = (item[name] or {}).get("centerPoint") if isinstance(item[name], dict) else None
                    if center:
                        key = (str(second), round(float(center["lat"]), 4), round(float(center["lon"]), 4))
                        index.setdefault(key, (module, name))
        return index

    @staticmethod
    def _effect_origin(effect: dict, index: dict) -> tuple[str | None, str | None]:
        if effect.get("sourceTag"):
            return index.get(("ambient", effect["sourceTag"]), (None, effect["sourceTag"]))
        keyframes = effect.get("keyframes") or {}
        for second in sorted(keyframes, key=float):
            center = keyframes[second].get("centerPoint")
            if center:
                key = (str(second), round(float(center["lat"]), 4), round(float(center["lon"]), 4))
                if key in index:
                    return index[key]
        return None, None

    def parse_to_xml(self, modules_status: dict) -> str:
        """Conversão antiga (sem associação label -> efeito), usada pelo /suggest-effects."""
        return self._parser().convert(
            modules_status,
            video_src=modules_status.get("video_name", "video.mp4"),
            video_duration=modules_status.get("video_duration"),
        )
