FROM docker.io/node:26-alpine3.24 AS build-stage

LABEL IMAGE="maintenance-page-kaapana"
LABEL VERSION="0.3.0"
LABEL BUILD_IGNORE="False"

WORKDIR /kaapana/app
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

COPY --from=build-stage /kaapana/app/dist /app/maintenance
COPY --from=build-stage /kaapana/app/nginx.conf /etc/nginx/nginx.conf

USER 1000
