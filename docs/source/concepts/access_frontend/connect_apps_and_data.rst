.. _concepts_connect_apps_and_data:

Connecting Viewers and Applications to Data
###############################################

Connecting a viewer or application to Kaapana's data is mostly a matter of configuration, not code -- the viewer or app is currently wired to specific storage endpoints (Minio, dicomweb-api).

Connecting to DICOM Data
============================

**OHIF** (``ohif-viewer``, under the Store) and the **Slim Viewer** (``slim-viewer``, an application) both read DICOM from the :term:`DICOMweb API<dicomweb-api>`, at an address they derive at runtime from the page's own URL.
Opened under ``/project/<id>/``, as the portal links them, they use ``https://<hostname>/project/<id>/dicomweb-api`` and show that project's studies only; opened without the prefix, they use ``https://<hostname>/dicomweb-api`` and show every study the user may read in any project (see :ref:`concepts_data_access_dicomweb`).
Neither viewer has a PACS address baked in: the DICOMweb API reads each series from the store the :ref:`Storage API<concepts_data_access_model>` records for it, so the viewers follow the Storage API's store registry.

Saving from the viewers is not available yet. Both viewers send a save (STOW-RS) to the address they read from (OHIF to its ``wadoRoot``, Slim through its ``write: true`` server flag), but the DICOMweb API only reads and no route takes the save, so it is refused.
An ingestion workflow is to take over the saves of the viewers.

Connecting to MinIO
=======================

Applications that need non-DICOM data connect to MinIO one of two ways, depending on what the application itself expects.
**Collabora** talks to MinIO's S3 API directly, using per-user, token-scoped credentials obtained via ``AssumeRoleWithWebIdentity``.
Applications that instead expect a plain filesystem, such as **MITK Workbench**, get one via a ``s3-mirror`` sidecar container: it is given the MinIO service address, project credentials, and a bucket path (``S3_SERVICE``, ``S3_USER``, ``S3_PASSWORD``, ``S3_PATH``), and mirrors that bucket path to and from a local directory the application reads and writes as an ordinary filesystem.

Future Direction
====================

The plan is to route this through the :ref:`Data API<concepts_architecture_data_api>` instead: a filesystem-style view over arbitrary data, with DICOM access going through the DICOMweb API.
