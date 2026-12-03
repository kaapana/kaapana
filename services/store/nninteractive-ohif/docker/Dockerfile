FROM docker.io/node:26-alpine3.24 AS ohif-plugins

RUN npm install -g pnpm@12.23.0

WORKDIR /build
COPY ohif-plugins/package.json ohif-plugins/pnpm-lock.yaml ohif-plugins/pnpm-workspace.yaml /build/
RUN pnpm install --frozen-lockfile
COPY ohif-plugins /build
RUN pnpm run build

FROM python:3.12-slim

LABEL IMAGE="nninteractive-proxy"
LABEL BUILD_IGNORE="False"

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update -y && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /kaapana/app

COPY files/requirements.txt /kaapana/app/requirements.txt
RUN pip install --upgrade pip setuptools wheel \
    && pip install -r /kaapana/app/requirements.txt

COPY files/app /kaapana/app/app
COPY --from=ohif-plugins /build/dist /kaapana/app/plugins

EXPOSE 8002

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8002"]
