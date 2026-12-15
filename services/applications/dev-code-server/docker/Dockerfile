# code-server comes from the shared install image (base-images/base-code-server): the
# Python base images no longer carry it.
FROM local-only/base-code-server:latest AS code_server
FROM local-only/base-python-gpu:latest

LABEL IMAGE="dev-code-server"
LABEL BUILD_IGNORE="False"

COPY --from=code_server /usr/lib/code-server /usr/lib/code-server
COPY --from=code_server /usr/bin/code-server /usr/bin/code-server
COPY --from=code_server /root/.local/share/code-server /root/.local/share/code-server

# For the users' own plots; the base images carry no plotting libraries.
RUN pip3 install -c https://codebase.helmholtz.cloud/kaapana/constraints/-/raw/0.7.0/constraints.txt plotly==5.24.1 seaborn==0.13.2

RUN apt-get update && apt-get install -y --no-install-recommends \
    gnupg \
    libssl-dev \
    libxml2-dev \
    libcurl4-openssl-dev \
    software-properties-common \
    gdebi-core \
    && rm -rf /var/lib/apt/lists/*

# Install R
RUN mkdir -p /usr/share/keyrings && \
    curl -fsSL https://cloud.r-project.org/bin/linux/ubuntu/marutter_pubkey.asc \
        | gpg --dearmor -o /usr/share/keyrings/cran.gpg && \
    echo "deb [signed-by=/usr/share/keyrings/cran.gpg] https://cloud.r-project.org/bin/linux/ubuntu noble-cran40/" \
        > /etc/apt/sources.list.d/cran.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends r-base r-base-dev && \
    rm -rf /var/lib/apt/lists/* && \
    R --silent --no-echo --no-save --no-restore -e "install.packages(c('languageserver','httpgd'), repos='https://cloud.r-project.org')"

# Install code-server extensions
RUN code-server --install-extension ms-toolsai.jupyter && \
    code-server --install-extension REditorSupport.r && \
    code-server --install-extension ms-toolsai.jupyter-keymap && \
    code-server --install-extension ms-toolsai.jupyter-renderers

# Create workspace & entrypoint
WORKDIR /kaapana
EXPOSE 8080

COPY files/entrypoint.sh /entrypoint.sh
COPY files/README.md /kaapana/README.md

RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
