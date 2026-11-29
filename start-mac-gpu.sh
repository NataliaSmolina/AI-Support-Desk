#!/bin/bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

if [[ "$(uname -sm)" != "Darwin arm64" ]]; then
    echo "Для этого запуска нужен Mac с Apple Silicon." >&2
    exit 1
fi

model=$(docker compose config --format json |
    /usr/bin/plutil -extract services.worker.environment.LLM_MODEL raw -o - -)
if ! docker info --format '{{.ServerVersion}}' >/dev/null; then
    echo "Откройте Docker Desktop и дождитесь запуска Docker Engine." >&2
    exit 1
fi

runtime_dir="$PWD/infra/llm/.native-runtime"
ollama_host=127.0.0.1:11434
ollama_bin=$(command -v ollama || true)
if [[ -f "$runtime_dir/installed.json" ]]; then
    version=$(/usr/bin/plutil -extract version raw -o - "$runtime_dir/installed.json")
    if [[ -x "$runtime_dir/$version/ollama" ]]; then
        ollama_bin="$runtime_dir/$version/ollama"
        export OLLAMA_MODELS="$runtime_dir/models"
    fi
fi

if [[ -z "$ollama_bin" ]]; then
    echo "Установите Ollama для macOS и повторите запуск." >&2
    exit 1
fi

api_url="http://$ollama_host/api/version"
if ! curl -fsS --max-time 2 "$api_url" >/dev/null 2>&1; then
    mkdir -p "$runtime_dir"
    log_file="$runtime_dir/gpu.log"
    OLLAMA_HOST="$ollama_host" nohup "$ollama_bin" serve >>"$log_file" 2>&1 </dev/null &
    if ! curl -fsS --max-time 2 --retry 15 --retry-connrefused --retry-delay 1 "$api_url" >/dev/null 2>&1; then
        echo "Ollama не запустилась. Проверьте $log_file." >&2
        exit 1
    fi
fi

if ! OLLAMA_HOST="$ollama_host" "$ollama_bin" show "$model" >/dev/null; then
    printf 'Загрузите модель командой OLLAMA_HOST=%q %q pull %q\n' "$ollama_host" "$ollama_bin" "$model" >&2
    exit 1
fi

docker compose up -d "$@"
