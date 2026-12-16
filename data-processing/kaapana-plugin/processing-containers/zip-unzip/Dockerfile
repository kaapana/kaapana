FROM local-only/base-python-cpu:latest

LABEL IMAGE="zip-unzip"
LABEL VERSION="3.1.0"
LABEL BUILD_IGNORE="False"

# 7-Zip extracts .7z and .rar uploads; .zip and .tar* use the Python standard library.
RUN apt-get update -y && apt-get install -y --no-install-recommends \
    7zip \
    7zip-rar \
    && rm -rf /var/lib/apt/lists/*

COPY files/ /kaapana/app/

CMD ["python3","-u","/kaapana/app/process.py"]
