FROM local-only/base-landing-page:latest AS base-landing-resource


FROM docker.io/node:26.15.1-alpine3.24 AS build-stage
RUN npm install -g yarn

WORKDIR /app

COPY ./files ./

COPY --from=base-landing-resource /kaapana/app/public/favicon.ico ./public/favicon.ico
COPY --from=base-landing-resource /kaapana/app/src/assets/img/kaapana.png ./public/assets/img/logo.png
RUN yarn install

LABEL IMAGE="extension-manager-ui"
LABEL VERSION="0.0.0"
LABEL BUILD_IGNORE="False"

################################
######### DEVELOPMENT ##########
################################
# EXPOSE 5173
# CMD ["yarn", "dev", "--host", "0.0.0.0", "--port", "5173"]


################################
######### PRODUCTION ###########
################################
RUN yarn build

FROM nginxinc/nginx-unprivileged:1.31.2-alpine

USER 0
RUN mkdir /app && chown 1000 /app
COPY --from=build-stage /app/dist /app
COPY --from=build-stage /app/nginx.conf /etc/nginx/nginx.conf
RUN chown 1000 /etc/nginx/nginx.conf

USER 1000