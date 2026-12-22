# build stage
FROM docker.io/node:26.15.1-alpine3.24 AS build-stage

LABEL REGISTRY="local-only"
LABEL IMAGE="base-landing-page"
LABEL VERSION="latest"
LABEL BUILD_IGNORE="False"

WORKDIR /kaapana/app
COPY files/kaapana_app/package*.json ./
RUN npm install -g npm@11.16.0 && npm install
COPY files/kaapana_app .