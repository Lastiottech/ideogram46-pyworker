"""Vast.ai Serverless PyWorker — Ideogram 4.6 dev (ComfyUI) manken giydirme.

Bu repo (PYWORKER_REPO) ``start_server.sh`` tarafindan klonlanir; kokte
``worker.py`` goruldugu icin dogrudan bu dosya calisir (bkz. baslangic betigi
``python3 -m worker``). Temel iskelet upstream ``workers/comfyui-json``
worker'idir (hazirlik shim'i, log kuyrugu, BenchmarkConfig). Uzerine:

- ``request_parser`` kancasi: istemcinin dostca alanlarini
  (``model_image`` / ``product_image`` = URL veya base64, ``prompt``,
  ``use_magic_prompt``, ``width``/``height``, ``seed``) alip
  ``workflow_ideogram46_edit.json``'u doldurur ve api-wrapper'in bekledigi
  ``{"input": {"workflow_json": ...}}`` govdesine cevirir. Ham
  ``workflow_json`` gonderen istemciler (or. UTS Go istemcisi) oldugu gibi
  gecirilir.
- Benchmark: provisioning'in yazdigi ``BENCHMARK_JSON_PATH`` (1024x1536
  edit isi) kullanilir; yoksa ayni klasordeki workflow dosyasi ornek
  gorsellerle calistirilir; o da yoksa upstream SD1.5 fallback'ine dusulur.

Route: yalniz ``/generate/sync``; ComfyUI tek seferde tek gorsel urettigi
icin ``allow_parallel_requests=False``.
"""

import base64
import copy
import json
import logging
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

try:  # SDK, worker makinesinde start_server.sh tarafindan kurulur.
    from vastai import BenchmarkConfig, HandlerConfig, LogActionConfig, Worker, WorkerConfig
except Exception:  # yerel dry-run/test: modul yalniz parser fonksiyonlari icin yuklenir
    BenchmarkConfig = HandlerConfig = LogActionConfig = Worker = WorkerConfig = None  # type: ignore

try:
    from vastai.serverless.server.lib.data_types import JsonDataException
except Exception:  # SDK surumune gore yol degisebilir; 422 yerine ValueError yeter
    class JsonDataException(Exception):  # type: ignore
        def __init__(self, errors):
            self.message = errors
            super().__init__(str(errors))

# ComfyUI model configuration. The model server is ai-dock's
# comfyui-api-wrapper sitting in front of ComfyUI itself, not ComfyUI's
# own port (18188). We tail the api-wrapper's log rather than ComfyUI's
# and key off the api-wrapper's own structured readiness/fault signals:
#
#   BACKENDS_READY            — api-wrapper has confirmed every ComfyUI
#                               backend passes HTTP+WS probes.
#   BACKENDS_READY_TIMEOUT    — backends never reachable within
#                               api-wrapper's deadline. Worker is
#                               unrecoverable; mark errored.
#   BACKEND_UNRECOVERABLE     — CUDA fault / illegal memory access on a
#                               backend's GPU. Same fate.
#   Application startup failed — uvicorn's own ASGI lifespan failed.
MODEL_SERVER_URL           = 'http://127.0.0.1'
MODEL_SERVER_PORT          = 18288
MODEL_LOG_FILE             = os.getenv("MODEL_LOG_FILE", '/var/log/portal/api-wrapper.log')
MODEL_HEALTHCHECK_ENDPOINT = "/health"

MODEL_LOAD_LOG_MSG = [
    "BACKENDS_READY",
]

# LogAction.ModelError is fatal: the SDK calls backend_errored() and locks
# the worker into a permanent error state. Patterns must therefore only
# match conditions where the api-wrapper genuinely cannot serve requests.
# "CUDA out of memory" is deliberately NOT here (see on_info): it surfaces
# both as a misconfigured GPU (caught by the benchmark-failure path) and
# as a too-greedy client request, which is indistinguishable by substring.
MODEL_ERROR_LOG_MSGS = [
    "BACKENDS_READY_TIMEOUT",       # backends never reachable
    "BACKEND_UNRECOVERABLE",        # CUDA fault latched per backend
    "Application startup failed",   # uvicorn ASGI lifespan startup failed
]

# OOM satiri konsola bilgi olarak dusulur ama worker'i kilitlemez: tek bir
# 2K+ isteginin OOM'u tum makineyi oldurmemeli, istek hata dondurur.
MODEL_INFO_LOG_MSGS = [
    "CUDA out of memory",
]

log = logging.getLogger(__name__)

# --- Ideogram 4.6 edit iskeleti -----------------------------------------

HERE = Path(__file__).resolve().parent
WORKFLOW_PATH = Path(os.getenv("IDEOGRAM_WORKFLOW_PATH", HERE / "workflow_ideogram46_edit.json"))
BENCHMARK_ENV_PATH = os.getenv("BENCHMARK_JSON_PATH")
COMFY_INPUT_DIR = Path(os.getenv("COMFYUI_INPUT_DIR", "/workspace/ComfyUI/input"))
BENCHMARK_SAMPLE_IMAGE = "ideogram46_benchmark_sample.png"
BENCHMARK_WIDTH, BENCHMARK_HEIGHT = 1024, 1536

DEFAULT_PROMPT = (
    "Dress the model from image 1 in the exact lingerie/underwear product from image 2. "
    "Preserve the model's face, skin tone, hair, body proportions, pose, and the entire "
    "background from image 1 exactly the same, only replacing the clothing with realistic "
    "fabric fit, natural shadows, and lace details."
)

# DUGUM ID'LERI workflow_ideogram46_edit.json ile birebir ayni olmali.
NODE_PROMPT, NODE_MAGIC_SWITCH = "5", "6"
NODE_MAGIC_PROMPT, NODE_RANDOM_NOISE = "7", "11"
NODE_MODEL_IMAGE, NODE_RESIZE_MODEL = "55", "56"
NODE_PRODUCT_IMAGE, NODE_RESIZE_PRODUCT = "57", "58"

_IMAGE_FIELD_ALIASES = {
    1: ("model_image", "image_1", "image1", "mannequin_image", "model_image_url", "image_1_url"),
    2: ("product_image", "image_2", "image2", "product_image_url", "image_2_url"),
}

_DATA_URI_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,(.*)$", re.S)
_BARE_FILENAME_RE = re.compile(r"^[\w.\- ]+\.(png|jpe?g|webp|gif|bmp)$", re.I)


def _bad_request(field: str, message: str):
    raise JsonDataException({field: message})


def load_base_workflow() -> dict:
    """API bicimli Ideogram edit workflow'unu diskten oku (portable kopya)."""
    try:
        with open(WORKFLOW_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        _bad_request("workflow", f"workflow dosyasi okunamadi ({WORKFLOW_PATH}): {e}")


def _sniff_extension(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"\x89PNG":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return "png"


def resolve_image_ref(value, slot: int, request_id: str) -> str:
    """URL'yi oldugu gibi gecir (api-wrapper indirir); base64'u ComfyUI
    input klasorune dosyaya yazip adini dondur; yalın dosya adini aynen birak."""
    field = f"image_{slot}"
    if not isinstance(value, str) or not value.strip():
        _bad_request(field, "zorunlu alan bos")
    value = value.strip()

    if value.startswith(("http://", "https://")):
        return value

    m = _DATA_URI_RE.match(value)
    raw_b64 = m.group(1) if m else value
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except Exception:
        data = None
    if data:  # base64 gorsel verisi
        ext = _sniff_extension(data)
        filename = f"ideogram46_{slot}_{request_id}.{ext}"
        COMFY_INPUT_DIR.mkdir(parents=True, exist_ok=True)
        (COMFY_INPUT_DIR / filename).write_bytes(data)
        return filename

    if _BARE_FILENAME_RE.match(value):  # makinede hazir dosya adi (benchmark vb.)
        return value

    _bad_request(field, "gorsel http(s) URL, base64 veri veya hazir dosya adi olmali")


def _align32(n: int) -> int:
    return max(32, (int(n) + 16) // 32 * 32)


def _set_exact_resize(workflow: dict, node_id: str, width: int, height: int) -> None:
    """Resize dugumu 'stretch to multiple' yerine tam boyuta cevirir."""
    inputs = workflow[node_id]["inputs"]
    inputs["resize_type"] = "scale dimensions"
    inputs["resize_type.width"] = width
    inputs["resize_type.height"] = height
    inputs["resize_type.crop"] = "disabled"
    inputs.pop("resize_type.multiple", None)


def build_workflow(inp: dict) -> dict:
    """Dostca istek alanlarindan calistirilabilir workflow sozlugunu kur."""
    request_id = str(inp.get("request_id") or uuid.uuid4())
    prompt = inp.get("prompt") or DEFAULT_PROMPT
    use_magic = inp.get("use_magic_prompt", True)
    if not isinstance(use_magic, bool):
        _bad_request("use_magic_prompt", "boolean olmali")

    refs = {}
    for slot in (1, 2):
        value = None
        for alias in _IMAGE_FIELD_ALIASES[slot]:
            if inp.get(alias):
                value = inp[alias]
                break
        if value is None:
            _bad_request(f"image_{slot}", f"_{slot} gorseli eksik (model_image/product_image)")
        refs[slot] = resolve_image_ref(value, slot, request_id)

    width, height = inp.get("width"), inp.get("height")
    if (width is None) != (height is None):
        _bad_request("width/height", "boyut verilirse width ve height birlikte verilmeli")
    if width is not None and (not isinstance(width, int) or not isinstance(height, int)
                              or not (256 <= width <= 4096) or not (256 <= height <= 4096)):
        _bad_request("width/height", "256..4096 araliginda tamsayi olmali")
    if width is not None:
        width, height = _align32(width), _align32(height)

    seed = inp.get("seed")
    if seed is None:
        seed = random.randint(0, sys.maxsize)
    if not isinstance(seed, int) or not (0 <= seed <= 0xFFFFFFFFFFFFFFFF):
        _bad_request("seed", "0..2^64-1 araliginda tamsayi olmali")

    workflow = copy.deepcopy(load_base_workflow())
    workflow[NODE_MODEL_IMAGE]["inputs"]["image"] = refs[1]
    workflow[NODE_PRODUCT_IMAGE]["inputs"]["image"] = refs[2]
    workflow[NODE_PROMPT]["inputs"]["value"] = prompt
    workflow[NODE_MAGIC_SWITCH]["inputs"]["value"] = use_magic
    workflow[NODE_RANDOM_NOISE]["inputs"]["noise_seed"] = seed
    workflow[NODE_MAGIC_PROMPT]["inputs"]["seed"] = seed
    if width is not None:
        _set_exact_resize(workflow, NODE_RESIZE_MODEL, width, height)
        _set_exact_resize(workflow, NODE_RESIZE_PRODUCT, width, height)
    return {"request_id": request_id, "workflow_json": workflow}


def build_payload(inp: dict) -> dict:
    """api-wrapper govdesi: {"input": {...}} (+ s3/webhook gecisi)."""
    body = build_workflow(inp)
    for passthrough in ("s3", "webhook"):
        if inp.get(passthrough):
            body[passthrough] = inp[passthrough]
    return {"input": body}


def parse_ideogram_request(json_msg: dict) -> dict:
    """SDK request_parser: dostca alanlar -> workflow_json govdesi.

    ``workflow_json`` zaten varsa (UTS Go istemcisi gibi) istek aynen gecer.
    """
    if not isinstance(json_msg, dict):
        _bad_request("payload", "sozluk olmali")
    inp = json_msg.get("input", json_msg)
    if not isinstance(inp, dict):
        _bad_request("input", "sozluk olmali")
    if inp.get("workflow_json"):
        return json_msg if "input" in json_msg else {"input": inp}
    try:
        return build_payload(inp)
    except JsonDataException:
        raise
    except Exception as e:
        _bad_request("input", str(e))


def count_workload(payload: dict) -> float:
    """Kuyruk/olcekleme maliyeti: piksel sayisi (MP) ile orantili."""
    inp = (payload or {}).get("input", payload or {})
    w, h = inp.get("width") or 1024, inp.get("height") or 1536
    try:
        mp = (int(w) * int(h)) / (1024 * 1024)
    except Exception:
        mp = 1.5
    return max(0.5, min(5.0, mp / 1.5))


# --- Benchmark -----------------------------------------------------------

_FALLBACK_PROMPT = "a still life on a wooden table, soft daylight"


def _benchmark_workflow() -> dict | None:
    """Provisioning'in yazdigi BENCHMARK_JSON_PATH oncelikli; yoksa ayni
    klasordeki workflow'u ornek gorsel + 1024x1536 ile calistir."""
    if BENCHMARK_ENV_PATH and Path(BENCHMARK_ENV_PATH).is_file():
        try:
            with open(BENCHMARK_ENV_PATH) as f:
                wf = json.load(f)
            log.info("Using custom benchmark workflow from %s", BENCHMARK_ENV_PATH)
            return wf
        except (OSError, json.JSONDecodeError) as e:
            log.warning("benchmark dosyasi okunamadi, workflow dosyasina dusuluyor: %s", e)

    base = HERE / "workflow_ideogram46_edit.json"
    if not base.is_file():
        return None
    try:
        with open(base) as f:
            wf = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log.warning("workflow dosyasi okunamadi: %s", e)
        return None
    wf[NODE_MODEL_IMAGE]["inputs"]["image"] = BENCHMARK_SAMPLE_IMAGE
    wf[NODE_PRODUCT_IMAGE]["inputs"]["image"] = BENCHMARK_SAMPLE_IMAGE
    wf[NODE_PROMPT]["inputs"]["value"] = DEFAULT_PROMPT
    wf[NODE_RANDOM_NOISE]["inputs"]["noise_seed"] = "__RANDOM_INT__"
    _set_exact_resize(wf, NODE_RESIZE_MODEL, BENCHMARK_WIDTH, BENCHMARK_HEIGHT)
    _set_exact_resize(wf, NODE_RESIZE_PRODUCT, BENCHMARK_WIDTH, BENCHMARK_HEIGHT)
    return wf


def make_benchmark_payload() -> dict:
    """BenchmarkConfig.generator: her warm-up'ta bir 2K edit isi uretir.

    ``__RANDOM_INT__`` yer tutucusunu ai-dock api-wrapper sunucu tarafinda
    degistirir (upstream comfyui-json worker notu).
    """
    wf = _benchmark_workflow()
    if wf is not None:
        return {"input": {"request_id": f"bench-{random.randint(1000, 99999)}", "workflow_json": wf}}
    log.warning("benchmark workflow bulunamadi; SD1.5 fallback kullaniliyor (model yoksa worker ready olmaz)")
    return {
        "input": {
            "request_id": f"test-{random.randint(1000, 99999)}",
            "modifier": "Text2Image",
            "modifications": {
                "prompt": _FALLBACK_PROMPT,
                "width": 512,
                "height": 512,
                "steps": 20,
                "seed": random.randint(0, sys.maxsize),
            },
        }
    }


# --- Readiness shim ----------------------------------------------------
#
# Older api-wrapper versions (pre feat/backend-readiness-log-signals)
# never emit BACKENDS_READY, so the SDK's log tail would hang on warm-up
# indefinitely on those images. We probe the stack ourselves and append
# BACKENDS_READY to the log the SDK is tailing once reachable end-to-end.
_COMFY_BACKEND_URL  = "http://127.0.0.1:18188/system_stats"
_WRAPPER_HEALTH_URL = f"{MODEL_SERVER_URL}:{MODEL_SERVER_PORT}{MODEL_HEALTHCHECK_ENDPOINT}"

_READINESS_DEADLINE_S       = 600
_READINESS_PROBE_INTERVAL_S = 5
_READINESS_PROBE_GRACE_S    = 2


def _probe(url: str, timeout_s: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as r:
            return 200 <= r.status < 300
    except (urllib.error.URLError, OSError):
        return False


def _readiness_shim() -> None:
    time.sleep(_READINESS_PROBE_GRACE_S)
    deadline = time.monotonic() + _READINESS_DEADLINE_S
    while time.monotonic() < deadline:
        if _probe(_COMFY_BACKEND_URL) and _probe(_WRAPPER_HEALTH_URL):
            try:
                with open(MODEL_LOG_FILE, "a") as f:
                    f.write("BACKENDS_READY (synthesised by pyworker readiness shim)\n")
                log.info("readiness shim: stack reachable; emitted BACKENDS_READY")
            except OSError as e:
                log.warning("readiness shim: could not write to %s: %s", MODEL_LOG_FILE, e)
            return
        time.sleep(_READINESS_PROBE_INTERVAL_S)
    log.warning(
        "readiness shim: stack not reachable within %ds; "
        "letting SDK warm-up time out naturally",
        _READINESS_DEADLINE_S,
    )


def build_worker_config():
    if Worker is None:
        raise RuntimeError("vastai SDK kurulu degil; worker yalniz Vast makinesinde calisir")
    return WorkerConfig(
        model_server_url=MODEL_SERVER_URL,
        model_server_port=MODEL_SERVER_PORT,
        model_log_file=MODEL_LOG_FILE,
        model_healthcheck_url=MODEL_HEALTHCHECK_ENDPOINT,
        handlers=[
            HandlerConfig(
                route="/generate/sync",
                allow_parallel_requests=False,
                # 1/6 kuralı: her worker tam 1 görsel; 6 makine = 6 eşzamanlı iş.
                # Eşik 10 sn: kuyruk 10 sn'yi geçerse autoscaler 6'ya kadar açar.
                max_queue_time=10.0,
                request_parser=parse_ideogram_request,
                workload_calculator=count_workload,
                benchmark_config=BenchmarkConfig(
                    generator=make_benchmark_payload,
                    runs=3,
                    concurrency=1,
                ),
            )
        ],
        log_action_config=LogActionConfig(
            on_load=MODEL_LOAD_LOG_MSG,
            on_error=MODEL_ERROR_LOG_MSGS,
            on_info=MODEL_INFO_LOG_MSGS,
        ),
    )


if __name__ == "__main__":
    threading.Thread(target=_readiness_shim, name="readiness-shim", daemon=True).start()
    Worker(build_worker_config()).run()
