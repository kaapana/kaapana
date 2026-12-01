#!/bin/sh
set -e

export PYTHONPATH="$PWD"

# The migrations run here and not in the application, because every uvicorn worker would run them again.
alembic upgrade head

if [ -z "${DEV_FILES}" ]; then
    exec uvicorn app.main:app --workers "$WORKERS" --host 0.0.0.0 --port "$PORT" --root-path "$APPLICATION_ROOT" --access-log --forwarded-allow-ips '*'
else
    # Uvicorn cannot reload with more than one worker.
    exec uvicorn app.main:app --workers 1 --host 0.0.0.0 --port "$PORT" --root-path "$APPLICATION_ROOT" --access-log --reload --forwarded-allow-ips '*'
fi
