#!/usr/bin/env bash
# Foreground server owned by the user. Stop it with Ctrl+C.
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
model=granite-4.0-micro
gpu=
port=8000
verbose=false
usage() {
    echo "Usage: ./start_server.sh [--model granite-4.0-micro|granite-3.3-2b] [--gpu N] [--port N] [--verbose]"
}
while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --verbose) verbose=true; shift; continue ;;
        --model) model=${2:?Missing model} ;;
        --gpu) gpu=${2:?Missing GPU} ;;
        --port) port=${2:?Missing port} ;;
        *) usage >&2; exit 2 ;;
    esac
    shift 2
done
if [[ -v CUDA_VISIBLE_DEVICES ]]; then
    # Never widen an allocation inherited from the workstation or scheduler.
    gpu=${gpu:-${CUDA_VISIBLE_DEVICES%%,*}}
    if [[ ! $CUDA_VISIBLE_DEVICES =~ ^[0-9]+(,[0-9]+)*$ || ,$CUDA_VISIBLE_DEVICES, != *",$gpu,"* ]]; then
        echo "Choose a GPU allowed by CUDA_VISIBLE_DEVICES." >&2
        exit 2
    fi
else
    gpu=${gpu:-0}
fi
if [[ ! $gpu =~ ^[0-9]+$ || ! $port =~ ^[1-9][0-9]{0,4}$ ]] || ((port > 65535)); then
    usage >&2
    exit 2
fi
case "$model" in
    granite-4.0-micro)
        label="Granite 4.0 Micro"
        revision=56111ae135df9c53a78c99028e7bc24035a9e979 ;;
    granite-3.3-2b|granite-3.3-2b-instruct)
        label="Granite 3.3 2B"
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
server=(.venv/bin/vllm serve "$snapshot" --served-model-name "$repo"
    --host 127.0.0.1 --port "$port" --dtype bfloat16 --max-model-len 8192
    --max-num-seqs 1 --gpu-memory-utilization 0.55 --enforce-eager
    --generation-config vllm --disable-log-requests)
if $verbose; then
    exec "${server[@]}"
fi

mkdir -p logs
log=$(mktemp "logs/server-$port-XXXXXXXX.log")
echo "XBrainLab Assistant  |  $label  |  GPU $gpu"
echo "Starting server. This may take a few minutes..."

summarize() {
    # Keep draining shutdown diagnostics when Ctrl+C reaches the whole terminal.
    trap '' INT
    local line
    while IFS= read -r line || [[ -n $line ]]; do
        printf '%s\n' "$line" >&3
        case "$line" in
            *"Loading model from scratch"*) echo "Loading model weights..." ;;
            "INFO:"*"Application startup complete."*)
                echo "Ready  |  http://127.0.0.1:$port/v1"
                echo "Keep this window open. Press Ctrl+C to stop." ;;
        esac
    done 3>>"$log"
}

# SSH closes the terminal when this shell exits. Wait for both sides of the
# pipeline, then report the server's actual status, even after graceful cleanup.
interrupted=false
trap 'interrupted=true' INT
status=0
"${server[@]}" 2>&1 | summarize || status=$?
if $interrupted || ((status == 130 || status == 0)); then
    echo "Stopped."
else
    if grep -qiF 'address already in use' "$log"; then
        echo "Port $port is in use. Choose another port with --port." >&2
    elif grep -qiE 'CUDA out of memory|less than desired GPU memory utilization' "$log"; then
        echo "GPU $gpu has too little free memory. Check nvidia-smi." >&2
    elif grep -qF 'Application startup complete.' "$log"; then
        echo "Server stopped unexpectedly." >&2
    else
        echo "Server startup failed." >&2
    fi
    echo "Details: $PWD/$log" >&2
fi
exit "$status"
