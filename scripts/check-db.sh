#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
exec uv run --package support-bot python - <<'PY'
import sys

import psycopg
from pydantic import ValidationError

from support_bot.config import BotSettings

try:
    database_url = BotSettings().database_url
except ValidationError:
    sys.exit("Не удалось прочитать настройки бота. Проверь локальный .env.")

if database_url is None:
    sys.exit("DATABASE_URL не задан.")

try:
    with psycopg.connect(database_url.get_secret_value(), connect_timeout=5) as conn:
        conn.execute("SELECT 1").fetchone()
except (psycopg.Error, ValueError):
    sys.exit("Не удалось подключиться к PostgreSQL или выполнить проверочный запрос.")

print("Подключение к PostgreSQL работает.")
PY
