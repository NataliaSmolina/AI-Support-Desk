#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
exec uv run --package support-bot python -m support_bot.main
