# WARNING: THIS DOCKERFILE IS DEPRECATED AND WILL BE REMOVED IN FUTURE RELEASES!
# PLEASE USE THE MAINTAINED BASE IMAGE INSTEAD: `data-processing/base-images/base-python-cpu/Dockerfile`

FROM ubuntu:22.04

LABEL REGISTRY="local-only"
LABEL IMAGE="base-python-cpu-3.10"
LABEL VERSION="latest"
LABEL BUILD_IGNORE="False"

ENV DEBIAN_FRONTEND=noninteractive

WORKDIR /app
RUN apt-get update -y && apt-get install -y --no-install-recommends \
    git \
    htop \
    zip \
    unzip \
    nano \
    dcmtk \
    ca-certificates \
    build-essential \
    wget \
    curl \
    procps \
    python3.10 \
    python3-pip \
    python-is-python3 \
    && rm -rf /var/lib/apt/lists/*

# Common Python packages
RUN python -m pip install torch torchvision==0.17.1 torchaudio==2.2.1 --index-url https://download.pytorch.org/whl/cu118

COPY files/requirements.txt /app/
RUN python -m pip install --upgrade setuptools pip && pip3 install -c https://codebase.helmholtz.cloud/kaapana/constraints/-/raw/0.3.0/constraints.txt -r /app/requirements.txt

# Code server
RUN wget https://code-server.dev/install.sh
RUN /bin/bash install.sh --version 4.127.0
COPY --from=docker.io/node:24.24.0 /usr/local/bin/node /usr/lib/code-server/lib/node
RUN code-server --install-extension ms-python.python

WORKDIR /kaapana/app
