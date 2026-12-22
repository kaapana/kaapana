FROM local-only/base-nnunet-v2:latest

LABEL IMAGE="nnunet-gpu"
LABEL VERSION="03-22"
LABEL BUILD_IGNORE="False"

COPY files/ /kaapana/app/
WORKDIR /kaapana/app/

RUN apt update && apt install -y --no-install-recommends --allow-unauthenticated gcc python3-dev \
    && rm -rf /var/lib/apt/lists/*
# ENV TORCHDYNAMO_DISABLE=1
# ENV nnUNet_compile=f

CMD ["bash","/kaapana/app/start_nnunet.sh"]