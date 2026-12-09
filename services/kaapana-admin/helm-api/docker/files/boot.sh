#!/bin/sh
set -e

export PYTHONPATH="$PWD"

# The migrations run here, because inside the application every uvicorn worker would run them.
alembic upgrade head

exec uvicorn app.main:app --workers "$WORKERS" --host 0.0.0.0 --port "$PORT" --root-path "$APPLICATION_ROOT" --access-log --forwarded-allow-ips '*'
