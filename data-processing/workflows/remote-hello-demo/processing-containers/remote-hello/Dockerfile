FROM python:3.12-slim

LABEL IMAGE="remote-hello"
LABEL BUILD_IGNORE="False"

COPY processing-container.json /

WORKDIR /kaapana/app
COPY files/hello.py /kaapana/app/
