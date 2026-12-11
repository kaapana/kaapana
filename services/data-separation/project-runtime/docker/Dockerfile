FROM local-only/base-python-cpu:latest

LABEL IMAGE="project-runtime"
LABEL VERSION="0.1.0"
LABEL BUILD_IGNORE="False"

WORKDIR /app

COPY files/requirements.txt /app/
COPY --from=constraints 0.4.0.txt /constraints.txt
COPY --from=lib kaapana_containers /lib/kaapana_containers
COPY --from=lib task_api /lib/task_api
COPY --from=lib remote_compute_contract /lib/remote_compute_contract
RUN python -m pip install -c /constraints.txt --no-cache-dir -r /app/requirements.txt

COPY files/ /app
RUN chmod +x /app/boot.sh

CMD ["/app/boot.sh"]
