FROM ubuntu:24.04

LABEL REGISTRY="local-only"
LABEL IMAGE="base-python-cpu"
LABEL VERSION="latest"
LABEL BUILD_IGNORE="False"

ENV DEBIAN_FRONTEND=noninteractive

# Remove default non-root user 1000 introduced in ubuntu23.04, it affects all adduser commands in subsequent Dockerfiles
# https://bugs.launchpad.net/cloud-images/+bug/2005129
RUN userdel -r ubuntu

# Install apt packages
WORKDIR /app
RUN apt-get update -y && apt-get install -y --no-install-recommends \
    git \
    htop \
    zip \
    unzip \
    nano \
    dcmtk \
    ca-certificates \
    bzip2 \
    xz-utils \
    make \
    wget \
    curl \
    procps \
    python3.12 \
    python3.12-venv \
    python3-pip \
    python-is-python3 \
    && rm -rf /var/lib/apt/lists/*

# For python3.11+ externally managed environments are introduced
# It requires the use of venv, see PEP668 https://peps.python.org/pep-0668/

# Create venv to handle pip installations
RUN python3 -m venv /opt/venv
# Activate venv and upgrade pip inside it
RUN /opt/venv/bin/pip install --upgrade pip
# Make venv's python and pip accessible in the PATH
ENV PATH="/opt/venv/bin:$PATH"
ENV PIP_NO_CACHE_DIR=1

# Install requirements
COPY files/requirements.txt /app/
COPY --from=constraints 0.7.0.txt /constraints.txt
RUN python3 -m pip install --upgrade setuptools pip && pip3 install -c /constraints.txt -r /app/requirements.txt


# Install kaapanapy pip package
COPY files/kaapanapy-shim /app/kaapanapy-shim
WORKDIR /app/kaapanapy-shim
RUN python3 -m build 
RUN python3 -m pip install -c /constraints.txt dist/kaapanapy-0.0.1.tar.gz

WORKDIR /kaapana/app
