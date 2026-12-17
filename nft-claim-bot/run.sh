#!/usr/bin/env bash
set -euo pipefail

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

python - <<'PY'
import db
db.init()
print("db ready:", db.DB_PATH)
PY

gunicorn --bind "0.0.0.0:${PORT:-8080}" --workers 2 --threads 4 --timeout 60 web:app &
python sweeper.py &
python bot.py &
wait -n
