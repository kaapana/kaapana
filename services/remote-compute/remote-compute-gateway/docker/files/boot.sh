#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$SCRIPT_DIR"

# Set default values for environment variables
HOST=${HOST:-0.0.0.0}
PORT=${PORT:-8080}

TLS_ARGS=()
if [ -n "${SSL_CERTFILE:-}" ] || [ -n "${SSL_KEYFILE:-}" ]; then
    TLS_ARGS=(
        --ssl-certfile "${SSL_CERTFILE:?SSL_CERTFILE and SSL_KEYFILE must be set together}"
        --ssl-keyfile "${SSL_KEYFILE:?SSL_CERTFILE and SSL_KEYFILE must be set together}"
    )
elif [ "${ALLOW_HTTP:-false}" != "true" ]; then
    echo "Refusing to start without TLS: set SSL_CERTFILE and SSL_KEYFILE, or ALLOW_HTTP=true for a local test gateway" >&2
    exit 1
fi

echo "Starting remote compute gateway..."
exec uvicorn app.main:create_app --factory --workers 1 --host $HOST --port $PORT --access-log ${TLS_ARGS[@]+"${TLS_ARGS[@]}"}
