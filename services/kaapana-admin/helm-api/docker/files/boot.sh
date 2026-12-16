#!/bin/sh
set -e

export PYTHONPATH="$PWD"

# The service cannot work without helm, so the container stops here when helm does not run.
helm version --short

# The migrations run here, because inside the application every uvicorn worker would run them.
alembic upgrade head

if [ -z "${DEV_FILES}" ]; then
    exec uvicorn app.main:app --workers "$WORKERS" --host 0.0.0.0 --port "$PORT" --root-path "$APPLICATION_ROOT" --access-log --forwarded-allow-ips '*'
else
    # Uvicorn cannot reload with more than one worker.
    exec uvicorn app.main:app --workers 1 --host 0.0.0.0 --port "$PORT" --root-path "$APPLICATION_ROOT" --access-log --reload --forwarded-allow-ips '*'
fi
