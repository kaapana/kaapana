FROM python:3.12-slim

LABEL IMAGE="remote-compute-gateway"
LABEL VERSION="0.1.0"
LABEL BUILD_IGNORE="False"

RUN apt-get update -y && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home --shell /usr/sbin/nologin gateway \
    && install -d -o 1000 -g 1000 -m 700 /var/lib/remote-compute-gateway

WORKDIR /app

COPY files/requirements.txt /app/
COPY --from=lib remote_compute_contract /lib/remote_compute_contract
RUN python -m pip install --no-cache-dir -r /app/requirements.txt

COPY files/app /app/app
COPY files/boot.sh /app/boot.sh
RUN chmod +x /app/boot.sh

USER 1000
EXPOSE 8080

CMD ["/app/boot.sh"]
