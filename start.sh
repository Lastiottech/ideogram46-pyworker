#!/bin/bash
# Vast serverless template `onstart` ile ayni baslangic akisi:
# ai-dock ComfyUI stack'ini (entrypoint: ComfyUI + api-wrapper) baslat,
# ardindan PYWORKER_REPO'yu klonlayip kokteki worker.py'yi calistiran
# upstream start_server.sh'i cek ve calistir.
#
# Template env'de BACKEND / COMFYUI_* / BENCHMARK_JSON_PATH / PYWORKER_REPO
# tanimlidir (bkz. deploy_serverless.py). PYWORKER_REPO bu reponun
# (ideogram46-pyworker) URL'si olmalidir; varsayilan upstream repo generic
# comfyui-json worker'ini calistirir ve dostca alan parser'i OLMAZ.
set -euo pipefail

export BACKEND="${BACKEND:-comfyui-json}"
export PYWORKER_REPO="${PYWORKER_REPO:-https://github.com/Lastiottech/ideogram46-pyworker}"

if [ -x /entrypoint.sh ]; then
    /entrypoint.sh &
elif command -v entrypoint.sh >/dev/null 2>&1; then
    entrypoint.sh &
fi

wget -O - "https://raw.githubusercontent.com/vast-ai/pyworker/main/start_server.sh" | bash
