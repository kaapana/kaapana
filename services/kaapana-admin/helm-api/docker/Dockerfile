FROM local-only/base-python-cpu:latest

LABEL IMAGE="helm-api"
LABEL VERSION="0.0.1"
LABEL BUILD_IGNORE="False"

# renovate: datasource=github-releases depName=helm/helm
ENV HELM_VERSION="v4.3.3"
RUN curl -fsSL https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz | tar -xzO linux-amd64/helm > /usr/local/bin/helm && chmod +x /usr/local/bin/helm
# The build stops here when the downloaded binary does not run.
RUN helm version --short

WORKDIR /app

COPY files/requirements.txt /app/
COPY --from=constraints 0.7.0.txt /constraints.txt
RUN python -m pip install -c /constraints.txt --no-cache-dir -r /app/requirements.txt

COPY files/ /app
RUN chmod +x /app/boot.sh

# The service needs no root rights.
USER 1000:1000

CMD ["/app/boot.sh"]
