FROM docker.io/node:26.15.1-alpine3.24 as build-stage
RUN npm install -g yarn

WORKDIR /app
COPY files/ui/yarn.lock files/ui/package*.json ./
RUN yarn install

COPY files/ui .
RUN yarn build


FROM local-only/base-python-cpu:latest

LABEL IMAGE="kaapana-wopi"
LABEL VERSION="0.1.0"
LABEL BUILD_IGNORE="False"

COPY --from=build-stage /app/dist /app/ui/dist
WORKDIR /app

COPY files/requirements.txt /app/
RUN python -m pip install -c https://codebase.helmholtz.cloud/kaapana/constraints/-/raw/0.7.0/constraints.txt --no-cache-dir -r /app/requirements.txt

COPY files/run.sh /app
COPY files/app /app/app

ENTRYPOINT ["/app/run.sh"]