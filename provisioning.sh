#!/bin/bash
# Ideogram 4.6 dev (ComfyUI tek-dosya) provisioning — Vast template env
# PROVISIONING_SCRIPT olarak gist URL'iyle verilir (bkz. deploy_serverless.py).
# Bu betik pyworker klonlanmadan ONCE calisir: modelleri indirir, benchmark
# workflow'unu ve ornek benchmark gorselini yazar. Basarisiz olursa worker
# ready ISARETLENMEZ (SD1.5 fallback modeli olmadigi icin asla hazir olmaz).
#
# Guvenlik: Hive moderasyon anahtarlari TANIMLANMAZ (harici filtre yok).
set -uo pipefail

unset HIVE_TEXT_MODERATION_KEY HIVE_VISUAL_MODERATION_KEY

WORKSPACE_DIR="${WORKSPACE:-/workspace}"
COMFYUI_DIR="${WORKSPACE_DIR}/ComfyUI"
MODELS_DIR="${COMFYUI_DIR}/models"
INPUTS_DIR="${COMFYUI_DIR}/input"
MODEL_LOG="${MODEL_LOG:-/var/log/portal/comfyui.log}"
BENCHMARK_PATH="${WORKSPACE_DIR}/ideogram_benchmark.json"
SAMPLE_IMAGE="ideogram46_benchmark_sample.png"
SAMPLE_URL="https://raw.githubusercontent.com/Comfy-Org/workflow_templates/main/input/studio_portrait_young.png"
COMFY_REPO="ideogram-ai/Ideogram-4.6-dev-Comfy"

mkdir -p "$(dirname "$MODEL_LOG")" "$INPUTS_DIR" \
    "$MODELS_DIR"/{diffusion_models,text_encoders,loras,vae,checkpoints}

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$MODEL_LOG"; }

fail() { log "[ERROR] $1"; exit 1; }

# --- Hugging Face gated erisimi -------------------------------------------
# Depolar gated'dir; HF_TOKEN template env ile gelir (deploy sirasinda).
if [ -n "${HF_TOKEN:-}" ]; then
    export HF_TOKEN HUGGING_FACE_HUB_TOKEN="$HF_TOKEN"
    if command -v hf >/dev/null 2>&1; then
        hf auth login --token "$HF_TOKEN" >/dev/null 2>&1 \
            && log "hf auth login OK" \
            || log "[WARN] hf auth login basarisiz; HF_TOKEN env ile devam ediliyor"
    fi
else
    log "[WARN] HF_TOKEN tanimli degil; gated indirmeler yetkisiz kalabilir"
fi

if [ -f /venv/main/bin/activate ]; then
    # shellcheck source=/dev/null
    . /venv/main/bin/activate
fi

# --- Model indirme (paralel, retry'li) -------------------------------------
# Not: Comfy tek-dosya reposunda FP8 dosya YOKTUR; ComfyUI'nin UNETLoader ile
# yukledigi tek-dosya build int8_convrot'tur (resmi Comfy rehberi varsayilani,
# 24 GB karta sigar). Diffusers FP8 reposu ComfyUI'da yuklenemez.
#   diffusion_models/ideogram_4.6_int8_convrot.safetensors      (~8.9 GB)
#   text_encoders/qwen3vl_8b_int8_convrot.safetensors           (~8.7 GB)
#   loras/qwen3vl_8b_ideogram_4.6_magic_prompt_lora_bf16...     (~0.8 GB)
#   vae/flux2-vae.safetensors (Comfy-Org/flux2-dev)             (~0.3 GB)
download_hf_file() {
    local repo="$1" file="$2" out="$3"
    local tmp lock="${out}.lock"
    mkdir -p "$(dirname "$out")"
    (
        flock -x -w 300 200 || { log "[ERROR] lock alinamadi: $out"; exit 1; }
        [ -f "$out" ] && { log "zaten var, atlaniyor: $out"; exit 0; }
        tmp=$(mktemp -d)
        local attempt=1 delay=5
        while [ $attempt -le 4 ]; do
            log "indiriliyor: $repo/$file (deneme $attempt/4)"
            if hf download "$repo" "$file" --local-dir "$tmp" >>"$MODEL_LOG" 2>&1 \
                && [ -f "$tmp/$file" ]; then
                mv "$tmp/$file" "$out"
                rm -rf "$tmp"
                log "tamam: $out"
                exit 0
            fi
            log "[WARN] indirme basarisiz ($repo/$file), ${delay}s sonra tekrar"
            sleep $delay; delay=$((delay * 2)); attempt=$((attempt + 1))
        done
        rm -rf "$tmp"
        log "[ERROR] indirilemedi: $repo/$file"
        exit 1
    ) 200>"$lock"
    rm -f "$lock"
}

download_hf_file "$COMFY_REPO" "diffusion_models/ideogram_4.6_int8_convrot.safetensors" \
    "$MODELS_DIR/diffusion_models/ideogram_4.6_int8_convrot.safetensors" &
p1=$!
download_hf_file "$COMFY_REPO" "text_encoders/qwen3vl_8b_int8_convrot.safetensors" \
    "$MODELS_DIR/text_encoders/qwen3vl_8b_int8_convrot.safetensors" &
p2=$!
download_hf_file "$COMFY_REPO" "loras/qwen3vl_8b_ideogram_4.6_magic_prompt_lora_bf16.safetensors" \
    "$MODELS_DIR/loras/qwen3vl_8b_ideogram_4.6_magic_prompt_lora_bf16.safetensors" &
p3=$!
download_hf_file "Comfy-Org/flux2-dev" "split_files/vae/flux2-vae.safetensors" \
    "$MODELS_DIR/vae/flux2-vae.safetensors" &
p4=$!

failed=0
for pid in $p1 $p2 $p3 $p4; do
    wait "$pid" || failed=1
done
[ $failed -eq 0 ] || fail "bir veya birkac model indirilemedi"

# --- Benchmark ornek gorseli ------------------------------------------------
if [ ! -f "$INPUTS_DIR/$SAMPLE_IMAGE" ]; then
    wget --quiet --tries=3 --timeout=120 -O "$INPUTS_DIR/$SAMPLE_IMAGE" "$SAMPLE_URL" \
        || fail "benchmark ornek gorseli indirilemedi: $SAMPLE_URL"
    log "benchmark ornek gorseli: $INPUTS_DIR/$SAMPLE_IMAGE"
fi

# --- Benchmark workflow (2K edit isi: 1024x1536) ----------------------------
# Workflow, PYWORKER_REPO'dan alinir (worker.py ile ayni sahneden); worker'in
# kendi tier-2 fallback'i de ayni mutasyonlari dosya yoksa uygular.
RAW_BASE=""
if [ -n "${PYWORKER_REPO:-}" ]; then
    slug="${PYWORKER_REPO%.git}"
    slug="${slug#https://github.com/}"
    RAW_BASE="https://raw.githubusercontent.com/${slug}/${PYWORKER_REF:-main}"
fi

write_benchmark() {
    python3 - "$INPUTS_DIR/$SAMPLE_IMAGE" "$BENCHMARK_PATH" "${RAW_BASE:-}" <<'PYEOF'
import json, sys, urllib.request

sample_path, out_path = sys.argv[1], sys.argv[2]
raw_base = sys.argv[3] if len(sys.argv) > 3 else ""
wf = None
if raw_base:
    url = raw_base.rstrip("/") + "/workflow_ideogram46_edit.json"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            wf = json.load(r)
    except Exception as e:
        print(f"[WARN] workflow reposundan alinamadi ({url}): {e}", file=sys.stderr)

if wf is None:
    # Son care: worker tier-2 fallback'i ayni isi yapar; burada bos gecsek de olur.
    print("[WARN] benchmark workflow uretilemedi; worker fallback devreye girer", file=sys.stderr)
    sys.exit(2)

sample = sample_path.rsplit("/", 1)[-1]
wf["55"]["inputs"]["image"] = sample
wf["57"]["inputs"]["image"] = sample
wf["11"]["inputs"]["noise_seed"] = "__RANDOM_INT__"
for node in ("56", "58"):
    inp = wf[node]["inputs"]
    inp["resize_type"] = "scale dimensions"
    inp["resize_type.width"] = 1024
    inp["resize_type.height"] = 1536
    inp["resize_type.crop"] = "disabled"
    inp.pop("resize_type.multiple", None)

with open(out_path, "w") as f:
    json.dump(wf, f)
print(f"benchmark workflow yazildi: {out_path}")
PYEOF
}

if write_benchmark "$RAW_BASE" >>"$MODEL_LOG" 2>&1; then
    log "benchmark workflow hazir: $BENCHMARK_PATH"
else
    log "[WARN] benchmark workflow yazilamadi; worker tier-2 fallback kullanilacak ($BENCHMARK_PATH yok)"
fi

# --- ComfyUI surum kontrolu (>= 0.48.0: native Ideogram 4.6 dugumleri) -----
VERSION_FILE="$COMFYUI_DIR/comfyui_version.py"
if [ -f "$VERSION_FILE" ]; then
    ver=$(python3 -c "
import re
t = open('$VERSION_FILE').read()
m = re.search(r'__version__\s*=\s*[\"\\']([^\"\\']+)', t)
print(m.group(1) if m else '')
" 2>/dev/null || true)
    if [ -n "$ver" ]; then
        log "ComfyUI surumu: $ver"
        python3 -c "
import sys
v = tuple(int(x) for x in '$ver'.split('.')[:3] if x.isdigit())
sys.exit(0 if v >= (0, 48, 0) else 1)
" || fail "ComfyUI $ver < 0.48.0: Ideogram 4.6 dugumleri yok (COMFYUI_VERSION=latest olmali)"
    else
        log "[WARN] ComfyUI surumu ayristirilamadi: $VERSION_FILE"
    fi
else
    log "[WARN] surum dosyasi yok ($VERSION_FILE); ComfyUI entrypoint tarafindan kuruluyor olabilir"
fi

log "✓ provisioning tamam"
