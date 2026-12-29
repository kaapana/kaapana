.. _monitoring:

Prometheus, Loki, Grafana
^^^^^^^^^^^^^^^^^^^^^^^^^

To keep track of the current status of the Kaapana platform, we've implemented a monitoring stack comprising Prometheus and Grafana. 
Prometheus collects and stores various metrics in the form of time series data, which can then be visualized through Grafana.
Additionally, we utilize `Loki <https://grafana.com/oss/loki/>`_ to collect and aggregate logs of all :term:`containers<container>`, which can also be visualized in Grafana.
Loki keeps logs for 7 days; logs of Keycloak and oauth2-proxy, which record logins and web access, are kept for 90 days.
These logs contain user names, client IP addresses and requested paths, which can include Study and Series UIDs.
Set the period to match the rules of your site, see :ref:`change_log_retention`.
Both periods and the list of apps with the longer period are values of the Loki chart (``loki.retention_period``, ``loki.auth_log_retention.period`` and ``loki.auth_log_retention.apps``).
A log search in Grafana may span the whole period.
Access Grafana via the System menu, where you can visually inspect crucial metrics such as disk space, CPU and GPU memory usage, and network pressure.

Change the log retention
************************

To change the periods permanently, edit ``services/monitoring/loki/loki-chart/values.yaml`` before you :ref:`build the platform <build>`:

.. code-block:: yaml

   loki:
     retention_period: 7d   # all other logs
     auth_log_retention:
       period: 90d          # logs of Keycloak and oauth2-proxy

To change the periods on a running platform, do these steps on the server:

#. Open the Loki configuration:

   .. code-block:: bash

      microk8s.kubectl -n services edit configmap loki-config

#. Below ``limits_config``, change ``retention_period`` (all other logs) or ``period`` in ``retention_stream`` (logs of Keycloak and oauth2-proxy).

#. Restart Loki to apply the change:

   .. code-block:: bash

      microk8s.kubectl -n services delete pod -l app.kubernetes.io/name=loki

The next deployment of the platform sets the periods back to the values of the Loki chart.
