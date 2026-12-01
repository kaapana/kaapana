.. _concepts_architecture:

Backend Architecture
################################################

Kaapana is a cloud-native platform: every service and processing step runs as a Docker container on Kubernetes, packaged and installed as Helm charts (see :ref:`concepts_extensions_system`), and able to scale from one machine to a multi-node cluster (see :ref:`concepts_multi_node_architecture`). Authentication is standardized on OAuth2 / OpenID Connect against Keycloak as the identity provider -- see :ref:`concepts_authorization_flow` for the full request chain.

The rest of this page is about a narrower, second axis of that architecture: the custom, in-house services that make up the backend -- what each one owns, what it's built with, and which are legacy pieces being replaced. This is the canonical description of these services; other pages link back here instead of repeating it.

Until Kaapana 0.5.x, almost the entire backend lived in a single service, :term:`kaapana-backend`.
It managed workflow jobs (tightly coupled to Apache Airflow), DICOM/dataset metadata in OpenSearch, platform settings, file uploads, and federated instance-to-instance communication, all in one FastAPI application with one database schema.
That coupling made it hard to evolve one concern (say, supporting a workflow engine other than Airflow) without risking every other concern in the same service.

Starting with **Kaapana 0.6.0**, new, narrowly scoped services were introduced *alongside* :term:`kaapana-backend` to take over specific responsibilities, one concern at a time.
Each new service follows the same pattern: a FastAPI backend, its own PostgreSQL database, and a dedicated Vue 3 frontend.
:term:`kaapana-backend` keeps running the concerns that have not moved to a new service yet.

Kube-Helm
================================================

**Kube-Helm** is the other service that predates the Kaapana 0.6.0 decomposition alongside :term:`kaapana-backend`: a FastAPI service that currently does two unrelated jobs at once.

* **Distribution** -- it receives uploaded Helm charts and container images (the file-upload endpoints behind the *Local build and manual upload* and *Air-gapped transfer* paths in :ref:`concepts_workflow_distribution`) and runs ``helm install``/``helm delete`` for them.
* **Running applications** -- it tracks active applications (which ones are running, in which project) and completes them when their workflow signals they're done.

Both jobs are being split out into their own focused services, following the same pattern as the rest of this page: distribution into the OCI-based **Extension Manager** (below), and application/workflow execution into **Workflow API**. Plain Helm install/delete -- for whatever Extension Manager doesn't cover yet -- is planned to move into its own **Helm API** next.

Task API
================================================

Historically, every :term:`processing-container` was wired into a workflow through Python code: a :term:`local-operator` or a ``KaapanaBaseOperator`` subclass in an Airflow DAG.
The **Task API** -- ``task_api``, a Python library rather than a deployed service -- turns that wiring into a declared contract instead: a processing-container ships a ``processing-container.json`` file describing its task templates, inputs/outputs and command, and a small runner library (usable with Kubernetes or plain Docker) executes it based on that declaration alone.

A task template can declare several named input and output channels, and ``KaapanaTaskOperator``'s ``iochannel_maps`` wires an upstream task's output channel to a downstream task's input channel. Composing processing-containers into a multi-step, multi-modal workflow becomes a declared mapping between channel names, rather than custom Python code moving files between containers.

See :ref:`processing_container_dev_guide` for the full schema and how to build a compliant container.

In practice, ``KaapanaBaseOperator`` now uses the Task API's Kubernetes runner internally to start its pods, so every existing DAG already benefits from it indirectly.
Kaapana is moving toward writing new DAGs directly against the Task API through ``KaapanaTaskOperator``: the ``register-dicoms`` and ``test-task-operator`` example workflows already use it this way, with more DAGs adopting the same pattern going forward.

Workflow API
=================================================

:term:`kaapana-backend` originally exposed workflow jobs as a thin wrapper around Airflow's own concepts: a job *was* an Airflow DAG-run, addressed by DAG id.
The **Workflow API** -- ``workflow-api``, FastAPI + PostgreSQL, paired with the ``workflow-ui`` Vue 3 frontend -- replaces that with its own persistent model:

* **Workflow** -- a named, versioned definition. Each edit creates a new **WorkflowRevision**; earlier revisions can be restored.
* **WorkflowRun** -- one execution of a specific revision, with an overall lifecycle status.
* **Task** / **TaskRun** -- the steps of a workflow and their per-run execution status and logs.

Everything that actually talks to the execution engine is behind a ``WorkflowEngineAdapter`` interface.
An Airflow adapter implements this interface by driving Airflow's REST API and mapping Airflow DAG/task states onto the WorkflowRun/TaskRun model above; a dummy adapter exists for testing the API without Airflow at all.
Because the engine is hidden behind this interface, a future non-Airflow engine could be added without changing the Workflow/WorkflowRun model or its API.

.. _concepts_architecture_data_api:

Data API
=========================================

:term:`kaapana-backend`'s dataset endpoints are built directly on top of the DICOM metadata that Kaapana indexes in OpenSearch -- they answer questions like *"which series match this filter"*.
The **Data API** -- ``data-api``, FastAPI + PostgreSQL, paired with the ``data-ui`` Vue 3 frontend -- is a separate, more general interface for **data entities**: arbitrary records identified by a UUID, with

* schema-validated **metadata entries**, stored in the Data API's own database, and
* binary **artifacts** (e.g. a thumbnail or a generated report) attached to a metadata entry.

The Data API itself does not store the raw data it describes -- it stores metadata, and ``storage-api`` keeps where an entity's bytes are (its locations).
A workflow's non-DICOM output -- a radiomics feature table, a validation report -- gets the same UUID and schema-validation treatment as any other entity, instead of each workflow inventing its own file layout and metadata convention.
It currently coexists with the DICOM/OpenSearch metadata search that :term:`kaapana-backend` provides.
Because any record -- a model, a training run, a dataset -- is just another entity, and an entity can link to other entities, the Data API can also represent relationships such as data provenance or a fine-tuned model's lineage back to its base model or training data.
There is no dedicated support for ML models specifically yet -- no model registry, no versioning beyond the generic entity/link mechanism above. The idea is to build that on top of the same entity model rather than a separate system; the concrete design is TBD.

Extension Manager
================================================

Introduced in Kaapana 0.7.0, the **Extension Manager** -- ``extension-manager-service``, FastAPI + PostgreSQL, paired with the ``extension-manager-ui`` Vue 3 frontend -- is a service responsible for distributing software -- tasks, workflows and applications -- pulled from an OCI registry. Currently, it lives alongside the existing Helm-chart upload path (still handled by **Kube-Helm**, above) and supports an installer for the ``workflow-v1`` content type; installers for tasks and applications are anticipated. See :ref:`concepts_extensions_system` for how this fits alongside the Helm-chart upload path.

Access Information Interface (AII)
================================================

The **Access Information Interface** -- ``access-information-interface``, FastAPI + PostgreSQL, paired with the ``project-management-ui`` Vue 3 frontend -- describes the roles and rights users hold within projects -- it is the service behind the rights/roles/projects model described in :ref:`Access Control<access_control_root>`. Unlike the services above, it isn't part of the :term:`kaapana-backend` decomposition: it addresses project-level multi-tenancy, a separate concern from splitting up the legacy monolith.

.. _concepts_architecture_dicom_web_filter:

DICOM Web Filter
================================================

The **DICOM Web Filter** -- ``dicom-web-filter``, FastAPI + PostgreSQL -- sits in front of DICOMweb (STOW-RS) ingestion (see the :ref:`service-process-incoming-dcm<service_process_incoming_dcm>` DAG for what happens once a series is received) and adds data/project separation on top of the internal PACS. It speaks DICOMweb to the internal dcm4chee PACS, whose address is fixed in its deployment (see :ref:`concepts_external_pacs`), and gives fine-grained control over which user or project can access a given DICOM series.
OHIF and SLIM no longer read through it (see the DICOMweb API below). It still takes ingest's uploads and deletes, and the reads of the workflow helper, which processing-containers and the Datasets view's download use.

.. _concepts_architecture_dicomweb_api:

DICOMweb API
================================================

The **DICOMweb API** -- ``dicomweb-api``, FastAPI, without a database of its own -- serves DICOMweb search (QIDO-RS) and retrieve (WADO-RS) to OHIF and SLIM from the :ref:`Data API<concepts_architecture_data_api>` and ``storage-api``.
It runs side by side with the DICOM Web Filter, which keeps serving everything else.
It decides no right itself: it calls the two services with the caller's token and project, so the viewers follow the :ref:`data access model<concepts_data_access_dicomweb>`.

* **Search** is answered from the Data API. Every series entity carries a small search record, the metadata entry ``dicomweb``, and the service groups these records by study or by series with the Data API's aggregate query.
  Ingest writes the record of each series from the files it received.
  The service learns which attributes the records hold, and at which level, from the record's schema in the Data API, which each worker reads at most once a minute; a search before the schema is registered finds nothing.
* **Everything below a series** -- its instance list, headers, frames, bulk data, whole instances and rendered instances -- is read from the series' store through ``storage-api`` on every request; nothing is cached.
  A PACS store answers these reads itself; an S3 store holds a series as one object per instance, named ``<SOPInstanceUID>.dcm``, which ``storage-api`` reads in place.
* **Saves** (STOW-RS) from the viewers are not served yet: the service only reads, and no route takes them.

It depends on the Data API and ``storage-api``, which verify the token it passes on.

**Configuration.** The ingest operator ``LocalDataApiDicomwebEntryOperator`` of ``service-process-incoming-dcm`` writes the search record, to the entities the data-api upload before it lists, and registers the record's schema. Its arguments ``study_attributes`` and ``series_attributes`` list, per level, the DICOM keywords the record holds; a search can match and answer exactly these. Their defaults:

.. code-block:: python

   study_attributes = ("StudyInstanceUID", "StudyDate", "StudyTime", "AccessionNumber", "StudyDescription", "StudyID",
                       "ReferringPhysicianName", "PatientName", "PatientID", "PatientBirthDate", "PatientSex")
   series_attributes = ("SeriesInstanceUID", "Modality", "SeriesNumber", "SeriesDescription", "SeriesDate", "SeriesTime")

* ``StudyInstanceUID`` always belongs to the study level; ``SeriesInstanceUID``, ``Modality`` and ``NumberOfSeriesRelatedInstances`` always to the series level, whatever the lists say.
* A keyword belongs to one level only and must name a DICOM attribute with text or number values; the two levels together, their fixed attributes included, may hold at most 33 single-valued attributes.
  The operator checks the lists when Airflow loads its DAG, and a DAG with a list it cannot use fails to load; Airflow shows the reason.
* The operator registers the schema of its lists only while the Data API has none for ``dicomweb``, and leaves a registered one as it is.
  After a change of the lists, an admin must update the registered schema: one property per attribute, with its JSON type and its level, ``study`` or ``series``, in ``x-level``.
  Until then the Data API refuses every record holding an attribute the schema lacks, so ingest fails for such series, and a search keeps to the attributes and levels the schema names; the service follows a changed schema within a minute.
* A changed list applies to records written after the change only: a search on a new attribute does not find series whose record is older until they are ingested again.

**Limits.**

* Free text -- person names and the value representations LO, SH, ST, LT and UT, such as descriptions -- matches regardless of case; codes such as ``Modality``, UIDs, dates and numbers match exactly.
  Case is mapped by the database under its locale, so letters outside ASCII may not match across case.
* ``*`` wildcards work on text and codes, and dates and times take ranges (``20240101-20241231``); a date and a time are matched separately, not as one point in time.
  A study search matches the study attributes and ``ModalitiesInStudy``, a series search the attributes of both levels, by keyword or tag.
  Any other attribute, and the ``?`` wildcard, are refused with **400**.
  ``includefield`` is ignored, as the kind of search fixes the attributes of its answer; ``fuzzymatching`` is ignored too, and the answer then carries a warning header saying so, except for the instance search within a series.
* An attribute with several values (value multiplicity above 1) is matched by exact single values only and left out of the answers.
* A study or series search answers at most 1,000 results, the default and maximum page size; a larger result is cut without a warning, and clients page with ``offset`` and ``limit``.
  An instance search answers every matching instance unless a ``limit`` is sent.
  A search without a match is answered with **204**, not an empty list.
* Not served: a search for instances across studies, study-level retrieve and metadata, thumbnails, XML answers and WADO-URI.
* A series held in several projects counts once among a study's series, but its instances count once per project a caller reads without a project scope.
* Rendered instances are passed through from a PACS store, which renders them by its defaults; rendering parameters are ignored.
  SLIM as shipped does not ask for them: it loads label and overview images as frames.
  For a series on S3 they are answered with **501**, even when a PACS location of lower download precedence holds the series too.
* A series on S3 is served as stored, without transcoding: a request for another transfer syntax is answered with **406**, and files in Explicit VR Big Endian, Deflated Explicit VR Little Endian or another transfer syntax ``storage-api`` does not read are refused with **422**.
  So is a compressed multi-frame instance without an offset table and with more than 10,000 fragments, and a header beyond 32 MiB or 500,000 elements.
* On S3, a header with more than 20,000 elements, as in large enhanced multi-frame instances, is parsed only one at a time per ``storage-api`` worker. A request that waits for its turn longer than 30 seconds is answered with **503** and ``Retry-After``, which the DICOMweb API passes on.

Future Direction
================

Kaapana is moving concerns out of :term:`kaapana-backend` and **Kube-Helm** into focused services one at a time. Distribution, Data Management, and Workflow Execution are already worked on and partially completed. Federation is expected to follow the same path into its own service, making it FL framework-agnostic.
