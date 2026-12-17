FROM node:24-alpine3.24 AS build

LABEL IMAGE="slim"
LABEL VERSION="0.35.0"
LABEL BUILD_IGNORE="False"

RUN apk add --no-cache ca-certificates git build-base
ADD --keep-git-dir=true https://github.com/MGHComputationalPathology/slim.git#v0.35.0 /src
WORKDIR /src

COPY local.js public/config/
COPY files/patch-dcmjs.js /src/
ARG REACT_APP_CONFIG=local
ARG PUBLIC_URL="/slim"

RUN yarn install --frozen-lockfile --network-timeout 100000
RUN node patch-dcmjs.js
RUN NODE_OPTIONS=--max_old_space_size=8192 yarn run build

FROM nginx:1.31-alpine3.24 AS app
COPY --from=build /src/build/ /usr/share/nginx/html/slim/

RUN apk update && apk upgrade libxml2

COPY files/conf /etc/nginx/conf.d/default.conf
EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
