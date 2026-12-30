# XBrainLab workstation

This folder runs a foreground, loopback-only vLLM server on Linux. Copy the four
files to the workstation. The desktop code, EEG data and research environment
are not needed here. Use a trusted machine and account. Other users on a shared
host can reach its loopback ports. SSH forwarding alone does not authenticate them.

## Prepare once

Use an available NVIDIA GPU with BF16 support, a driver compatible with the installed
PyTorch wheel, a C compiler, and uv (recommended) or Python 3.12 with venv, pip and
development headers. The tested machine used Ubuntu 24.04 and an RTX 4090 with
24 GB. This is a tested configuration, not a minimum. Check allocation and free
memory with `nvidia-smi` before starting.

```bash
chmod +x setup_server.sh start_server.sh
./setup_server.sh
```

Setup installs the server into this folder's `.venv`. It does not download model
weights. Reuse an existing Hugging Face hub cache by setting
`XBRAINLAB_MODEL_CACHE_DIR` to the directory containing `models--ibm-granite--*`.
Without an override the launcher checks `HF_HUB_CACHE`, then `$HF_HOME/hub`
(default `~/.cache/huggingface/hub`).

For a new cache, first review the IBM model card, license, disk budget and access
policy. With the Hugging Face CLI installed, download only the chosen snapshot.
The two BF16 checkpoints are approximately 6.34 GiB and 4.72 GiB respectively.
Use the same cache directory each time.

```bash
export XBRAINLAB_MODEL_CACHE_DIR="$HOME/XBrainLab-resources/models"
# Granite 4.0 Micro
hf download ibm-granite/granite-4.0-micro --revision 56111ae135df9c53a78c99028e7bc24035a9e979 --cache-dir "$XBRAINLAB_MODEL_CACHE_DIR"
# Alternatively, Granite 3.3 2B
hf download ibm-granite/granite-3.3-2b-instruct --revision 707f574c62054322f6b5b04b6d075f0a8f05e0f0 --cache-dir "$XBRAINLAB_MODEL_CACHE_DIR"
```

## Run one model

In the server folder, with the cache variable set in this shell, run one command.

```bash
./start_server.sh --model granite-4.0-micro --gpu 0 --port 8000
# Or, after stopping the first server
./start_server.sh --model granite-3.3-2b --gpu 0 --port 8000
```

The server reads the pinned weights offline. Wait for **Ready** and the API URL
before connecting. Loading can take several minutes on shared storage. Keep the
terminal open while using the Assistant. Press Ctrl+C to stop the server.

The default view shows progress and a short error message if startup fails.
Each launch creates a private diagnostic file under `logs/` in the server folder.
Failures include the file path. Keep logs private and remove old files after
troubleshooting. Add `--verbose` to print the original vLLM output directly
instead of writing a log file.

The server targets
55% GPU memory, one sequence and 8192 context tokens. It does not reserve a GPU
on a cluster scheduler. If the GPU is occupied, use an allocated one or wait.
When `CUDA_VISIBLE_DEVICES` lists numeric device IDs, the launcher defaults to
the first one. An explicit `--gpu` must belong to that list. An empty, disabled or
non-numeric allocation prevents startup.

In another terminal on the desktop, replace `user@workstation` with your SSH target.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8000:127.0.0.1:8000 user@workstation
```

In XBrainLab, open **Assistant Settings → Workstation**. Use
`http://127.0.0.1:8000/v1`, leave API Key empty for this default server, then
**Connect**, select the model and save. If the desktop port is busy, change the
first port in the SSH mapping and the desktop URL together. If the server port
is busy, change `--port` and the last port in the mapping.

**Stop** cancels a turn. **Disable Assistant** disconnects the desktop.
Neither shuts down the shared server. Press Ctrl+C in the server terminal to free
the GPU and in the SSH terminal to close forwarding. The environment and weights
can be reused. Deleting this dedicated `.venv` after shutdown removes the runtime
without deleting a shared model cache.

Only connect to a server authorized to receive your requests. The server receives
text including workflow context and possibly retrieved examples. Its logging and
retention policies are independent of the desktop.
