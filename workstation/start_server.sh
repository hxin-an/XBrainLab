#!/usr/bin/env bash
# Foreground server owned by the user. Stop it with Ctrl+C.
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
model=granite-4.0-micro
gpu=0
port=8000
usage() {
    echo "Usage: ./start_server.sh [--model granite-4.0-micro|granite-3.3-2b] [--gpu N] [--port N]"
}
while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --model) model=${2:?Missing model} ;;
        --gpu) gpu=${2:?Missing GPU} ;;
        --port) port=${2:?Missing port} ;;
        *) usage >&2; exit 2 ;;
    esac
    shift 2
done
if [[ ! $gpu =~ ^[0-9]+$ || ! $port =~ ^[1-9][0-9]{0,4}$ ]] || ((port > 65535)); then
    usage >&2
    exit 2
fi
case "$model" in
    granite-4.0-micro)
        revision=56111ae135df9c53a78c99028e7bc24035a9e979 ;;
    granite-3.3-2b|granite-3.3-2b-instruct)
        model=granite-3.3-2b-instruct
        revision=707f574c62054322f6b5b04b6d075f0a8f05e0f0 ;;
    *) usage >&2; exit 2 ;;
esac
if [[ ! -x .venv/bin/vllm ]]; then
    echo "Run ./setup_server.sh first." >&2
    exit 1
fi
cache=${XBRAINLAB_MODEL_CACHE_DIR:-${HF_HUB_CACHE:-${HF_HOME:-$HOME/.cache/huggingface}/hub}}
repo=ibm-granite/$model
snapshot="$cache/models--ibm-granite--$model/snapshots/$revision"
if [[ ! -f $snapshot/config.json ]] || ! compgen -G "$snapshot/*.safetensors" >/dev/null; then
    printf 'Missing %s at %s. See README.md for cache and download instructions.\n' "$repo" "$revision" >&2
    exit 1
fi
export CUDA_VISIBLE_DEVICES="$gpu" HF_HUB_OFFLINE=1 VLLM_NO_USAGE_STATS=1
exec .venv/bin/vllm serve "$snapshot" --served-model-name "$repo" \
    --host 127.0.0.1 --port "$port" --dtype bfloat16 --max-model-len 8192 \
    --max-num-seqs 1 --gpu-memory-utilization 0.55 --enforce-eager \
    --generation-config vllm --disable-log-requests
