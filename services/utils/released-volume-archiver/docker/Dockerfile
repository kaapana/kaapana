FROM docker.io/alpine:3.24.1

LABEL IMAGE="released-volume-archiver"
LABEL VERSION="0.0.1"
LABEL BUILD_IGNORE="False"

ENV KUBE_VERSION="v1.36.2"
# coreutils for `date -d`, which the retention cutoff needs.
RUN apk add --no-cache bash jq curl coreutils
RUN curl -LO https://dl.k8s.io/release/${KUBE_VERSION}/bin/linux/amd64/kubectl && chmod +x kubectl && mv ./kubectl /usr/local/bin/kubectl

COPY archive-released-volumes.sh /archive-released-volumes.sh
RUN chmod +x /archive-released-volumes.sh

ENTRYPOINT ["/archive-released-volumes.sh"]
