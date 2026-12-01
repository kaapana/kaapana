.. _concepts_external_pacs:

External PACS
################################

The platform's DICOM archive is the internal dcm4chee PACS. Two services talk to it over DICOMweb, each with an address of its own, and neither address is a Helm value today:

* The :ref:`DICOM Web Filter<concepts_architecture_dicom_web_filter>` takes ingest's uploads and deletes, and the reads of the workflow helper, which processing-containers use to fetch their input. Its PACS address is fixed in its deployment.
* ``storage-api`` reads and writes series through the PACS store ``dcm4chee`` of its store registry, which holds that store's address; it reads the series that OHIF and SLIM open through the :ref:`DICOMweb API<concepts_architecture_dicomweb_api>` (see :ref:`concepts_data_access_model`).

Two more components use the internal PACS directly: the Airflow scheduler mounts the PACS's storage volume for the re-index workflow, and admins reach the PACS's own interface under ``/dcm4chee-arc``.

There is therefore no single setting that points the platform at an external DICOMweb archive in place of the internal PACS.
Serving one project from the internal PACS and another from an external archive is not possible either: ingest writes every series to the same PACS.
