.. _migration_guide:

########################
Migration Guide
########################

+-------+-------+---------------------------+----------------------------------------------+
| From  | To    | What is preserved?        | What is lost?                                |
+=======+=======+===========================+==============================================+
| 0.7.X | Data  | - PACS images             | - Privacy of private datasets: they become   |
|       | API   | - Opensearch metadata     |   project datasets ``<name> (<username>)``   |
|       |       | - Datasets                | - Admin project's view of every project's    |
|       |       | - Thumbnails              |   data in OHIF and SLIM                      |
|       |       | - Validation results      |                                              |
+-------+-------+---------------------------+----------------------------------------------+
| 0.6.X | 0.7.X | - PACS images             | - Non-admin project workflow volumes         |
|       |       | - Opensearch metadata     |   (e.g. installed models in the namespace)   |
|       |       | - MinIO objects           | - External DICOM senders must switch         |
|       |       | - Users, roles and rights |   ``--call kp-<name>`` to ``kp-<short_id>``  |
+-------+-------+---------------------------+----------------------------------------------+
| 0.4.X | 0.5.X | - PACS images             | - CT thumbnails                              |
|       |       | - Opensearch metadata     | - Datasets scoped to admin project only      |
|       |       | - Keycloak users          | - Airflow logs scoped to admin project only  |
|       |       | - Static site results     |                                              |
|       |       | - Workflows               |                                              |
+-------+-------+---------------------------+----------------------------------------------+
| 0.3.X | 0.4.X | - Datasets                |                                              |
|       |       | - Airflow logs            |                                              |
|       |       | - PACS images             |                                              |
|       |       | - Opensearch metadata     |                                              |
|       |       | - Keycloak users          |                                              |
|       |       | - Thumbnails              |                                              |
|       |       | - Static site results     |                                              |
+-------+-------+---------------------------+----------------------------------------------+
| 0.2.X | 0.3.X | - PACS images             |                                              |
|       |       | - Metadata                |                                              |
+-------+-------+---------------------------+----------------------------------------------+
| 0.1.3 | 0.2.X | - PACS images             | - Airflow logs                               |
|       |       | - Datasets                | - Airflow config                             |
|       |       | - Workflows               |                                              |
+-------+-------+---------------------------+----------------------------------------------+

.. toctree::
    :hidden:
    :maxdepth: 3

    migration_guide/migration_dataapi
    migration_guide/migration_guide_0.7
    migration_guide/migration_guide_0.5
    migration_guide/migration_guide_0.4
    migration_guide/migration_guide_0.3
    migration_guide/migration_guide_0.2
