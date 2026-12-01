#!/bin/sh
set -e

export PYTHONPATH="$PWD"

# The migrations run here and not in the application, because every uvicorn worker would run them again.
alembic upgrade head

exec uvicorn app.main:app --workers "$WORKERS" --host 0.0.0.0 --port "$PORT" --root-path "$APPLICATION_ROOT" --access-log --forwarded-allow-ips '*'
