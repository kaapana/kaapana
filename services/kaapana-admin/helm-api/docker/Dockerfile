FROM local-only/base-python-cpu:latest

LABEL IMAGE="helm-api"
LABEL VERSION="0.0.1"
LABEL BUILD_IGNORE="False"

WORKDIR /app

# renovate: datasource=github-releases depName=helm/helm
ENV HELM_VERSION="v4.3.2"
RUN curl -fsSL https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz | tar -xzO linux-amd64/helm > /usr/local/bin/helm && chmod +x /usr/local/bin/helm

COPY files/requirements.txt /app/
COPY --from=constraints 0.7.0.txt /constraints.txt
RUN python -m pip install -c /constraints.txt --no-cache-dir -r /app/requirements.txt

COPY files/ /app
RUN chmod +x /app/boot.sh

CMD ["/app/boot.sh"]
