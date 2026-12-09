import asyncio
import base64
import mimetypes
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

# Metadados dos jobs disparados por esta API (o SensorySynch360 não guarda o nome do vídeo).
# Fica em memória: reiniciar a API perde o nome do vídeo, mas o job continua consultável.
_JOBS: dict[str, dict] = {}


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
            _JOBS[job_uid] = {
                "video_name": video_name or (Path(video_path).name if video_path else None),
                "modules": payload["modules"],
                "created_at": time.time(),
            }
        return res

    async def get_modules_status(self, job_uid: str) -> dict:
        return await asyncio.to_thread(
            self._request, "GET", "/api/get_modules_status", 30, params={"user_id": job_uid}
        )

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
            raise HTTPException(status_code=404, detail=f"Job não encontrado: {job_uid}")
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
        job = _JOBS.get(job_uid, {})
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

    def _parser(self, scene_id: str = "scene 1") -> MultiSelParser:
        return MultiSelParser(
            project_id="Project-1",
            title="MultiSEL for AMUSE VR",
            author=getattr(self.config, "author", "") or "",
            year=str(getattr(self.config, "year", "") or ""),
            scene_id=scene_id,
        )

    def effects_to_xml(self, effects: list, video_src: str, scene_id: str = "scene 1",
                       raw_status: dict | None = None) -> tuple[str, list[str], list[dict]]:
        """Converte a timeline do SensorySynch360 em MultiSEL e na lista amusevr_effects (formato do Unity)."""
        parser = self._parser(scene_id)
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
