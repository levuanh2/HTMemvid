#!/usr/bin/env bash
# Run the complete backend unit/component suite, including the tiny real CPU
# model regression, with isolated data and no configured external providers.
set -euo pipefail
cd "$(dirname "$0")/.."
sandbox="$(mktemp -d)"
trap 'rm -rf -- "$sandbox"' EXIT
mkdir -p "$sandbox/home" "$sandbox/data" "$sandbox/tmp" "$sandbox/hf"

# Keep PATH (active Python/venv and OCR binaries), but do not inherit secrets
# or app settings. The Python socket guard also applies to subprocesses.
offline_env=(
    "PATH=$PATH"
    "HOME=$sandbox/home"
    "TMPDIR=$sandbox/tmp"
    "LANG=C.UTF-8"
    "DATA_DIR=$sandbox/data"
    "SKIP_DOTENV=1"
    "SKIP_MODEL_LOAD=1"
    "OLLAMA_WARMUP=0"
    "EMBEDDING_WARMUP_ENABLED=0"
    "HF_HOME=$sandbox/hf"
    "HF_HUB_OFFLINE=1"
    "TRANSFORMERS_OFFLINE=1"
    "HF_HUB_DISABLE_TELEMETRY=1"
    "TOKENIZERS_PARALLELISM=false"
    "OMP_NUM_THREADS=1"
    "PYTHONPATH=$PWD/tests/offline_guard:$PWD"
)

env -i "${offline_env[@]}" python -B - <<'PYTHON'
import socket
import sitecustomize

assert sitecustomize.ACTIVE
assert socket.getaddrinfo("localhost", 0)
# Reserved documentation address: reject before actual DNS or connection.
with socket.socket() as sock:
    for call in (
        lambda: socket.getaddrinfo("192.0.2.1", 80),
        lambda: sock.connect(("192.0.2.1", 80)),
        lambda: sock.connect_ex(("192.0.2.1", 80)),
    ):
        try:
            call()
        except OSError as exc:
            assert "offline tests:" in str(exc), exc
        else:
            raise AssertionError("offline guard did not block non-loopback address")
PYTHON
env -i "${offline_env[@]}" python -B -m pytest -q -ra tests
