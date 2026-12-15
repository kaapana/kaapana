FROM local-only/base-ui:latest AS base-ui

FROM docker.io/node:26-alpine3.24 AS build-stage

LABEL IMAGE="maintenance-page-kaapana"
LABEL VERSION="0.3.0"
LABEL BUILD_IGNORE="False"

WORKDIR /kaapana/kaapana-admin/maintenance-page/docker/files
COPY --from=base-ui /kaapana/base-ui/docker/files/package.json /kaapana/base/base-ui/docker/files/package.json
COPY --from=base-ui /kaapana/base-ui/docker/files/dist /kaapana/base/base-ui/docker/files/dist
COPY files/package*.json ./
RUN npm install -g npm@11.16.0 && npm ci
COPY files .

################################
######### DEVELOPMENT ##########
################################
# EXPOSE 5173
# CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", "5173"]

################################
######### PRODUCTION ###########
################################
RUN npm run build

FROM nginxinc/nginx-unprivileged:1.31.2-alpine

COPY --from=build-stage /kaapana/kaapana-admin/maintenance-page/docker/files/dist /app/maintenance
COPY --from=build-stage /kaapana/kaapana-admin/maintenance-page/docker/files/nginx.conf /etc/nginx/nginx.conf

USER 1000
