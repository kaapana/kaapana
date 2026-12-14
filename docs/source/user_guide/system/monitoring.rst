.. _monitoring:

Prometheus, Loki, Grafana
^^^^^^^^^^^^^^^^^^^^^^^^^

To keep track of the current status of the Kaapana platform, we've implemented a monitoring stack comprising Prometheus and Grafana. 
Prometheus collects and stores various metrics in the form of time series data, which can then be visualized through Grafana.
Additionally, we utilize `Loki <https://grafana.com/oss/loki/>`_ to collect and aggregate logs of all :term:`containers<container>`, which can also be visualized in Grafana.
Loki keeps logs for 7 days; logs of Keycloak and oauth2-proxy, which record logins and web access, are kept for 90 days.
Both periods and the list of apps with the longer period are values of the Loki chart (``loki.retention_period``, ``loki.auth_log_retention.period`` and ``loki.auth_log_retention.apps``).
A log search in Grafana may span the whole period.
Access Grafana via the System menu, where you can visually inspect crucial metrics such as disk space, CPU and GPU memory usage, and network pressure.