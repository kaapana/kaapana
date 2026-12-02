.. _concepts_data_access_model:

Data Access Model
####################

.. warning::

   The :ref:`Data API<experimental_data_api>` and the Storage API are experimental.
   OHIF and SLIM already read DICOM through them, by way of the DICOMweb API; the Datasets view and workflows still use OpenSearch and dicom-web-filter.

The :term:`Data API<data-api>` stores *what* data exists and how it is described: entities, their metadata, the links between them and attached artifacts.
The :term:`Storage API<storage-api>` keeps where an entity's files lie and moves the bytes.
Both are reached through the gateway (browser, scripts) and directly inside the cluster (processing-containers, ingest), so neither relies on gateway policies alone: each service checks the caller's access token and project rights itself.
The :term:`DICOMweb API<dicomweb-api>` answers the viewers' DICOMweb requests from these two services; it passes the token on to them unread and decides no right itself (see :ref:`concepts_data_access_dicomweb`).

Who is calling
================

Each request carries a Keycloak access token, either as ``Authorization: Bearer <token>`` or as ``x-forwarded-access-token``, which the gateway sets for browser sessions.
Both services verify it against Keycloak's signing keys (issuer, audience, expiry); a missing or invalid token is answered with **401**.

From the token the services take the caller's user id (``sub``), whether the caller holds the realm role ``admin``, and the caller's rights per project.

Rights and roles
==================

Access is granted per project through :ref:`AII rights<aii>`.
Keycloak writes them into the token as claims, one list per claim key, e.g. ``"kaapana.ai/metadata": ["read_<project-id>", "write_<project-id>"]``.

.. list-table::
   :header-rows: 1
   :widths: 18 26 56

   * - Right
     - Claim
     - Allows, in that project
   * - ``metadata_read``
     - ``kaapana.ai/metadata``: ``read``
     - listing, querying, grouping and reading entities, their metadata, links and artifacts; finding DICOM studies and series in the viewers
   * - ``metadata_write``
     - ``kaapana.ai/metadata``: ``write``
     - creating, changing, moving and deleting them
   * - ``data_read``
     - ``kaapana.ai/data``: ``read``
     - listing an entity's stored locations and files, and downloading them; reading a stored DICOM series: its instances, headers, frames, bulk data and rendered images
   * - ``data_write``
     - ``kaapana.ai/data``: ``write``
     - uploading files to an entity

Read and write are independent rights; write does not include read.
Write alone lets a caller create entities and register schemas; changing, moving, linking or deleting an existing entity also needs ``metadata_read``, because an unreadable entity answers **404**.

By default the project roles ``scientist`` and ``principal-investigator`` hold all four rights.
The project role ``viewer`` holds ``metadata_read`` and ``data_read``, which makes it read-only in the Data API and the Storage API.
Services that check membership only, such as dicom-web-filter, treat a viewer like any member.
By default, every user is added to the ``public`` project as ``scientist`` at their first login, so everyone can read and write there.

Rights travel in the token, so a changed role takes effect with the next token refresh.
An archived project is read-only: its write rights are left out of the token.
A token issued before the project was archived keeps them until it is refreshed, and realm admins are not affected.

Project scope of a request
============================

Every request covers a set of projects, decided by the token and the ``Project`` header:

.. list-table::
   :header-rows: 1
   :widths: 20 40 40

   * - Caller
     - Without a ``Project`` header
     - With a ``Project`` header for project *P*
   * - Non-admin
     - every project in which the caller holds the needed right
     - *P*, if the caller holds the needed right there; otherwise **403**
   * - Realm ``admin``
     - every project, also entities without a home project
     - *P* only

The header only narrows the scope; it never grants anything the token does not.

Requests to ``/project/<id>/data-api/…``, ``/project/<id>/storage-api/…`` and ``/project/<id>/dicomweb-api/…`` get the header from the gateway (see :ref:`project_scoping`).
The gateway answers **403** if the id does not resolve to a project, or if a non-admin is not a member of it.
Clients inside the cluster set the header themselves, as JSON: ``{"id": "<project-uuid>"}``.
Unlike most project-scoped services, all three also answer requests without the header, across every project the caller holds the right in.
``KaapanaApiService`` sends ``data-api``, ``storage-api`` and ``dicomweb-api`` endpoints without the prefix; write ``project/<id>/`` in front of the endpoint to narrow a call (see :ref:`concepts_programmatic_access`).

The home project of an entity
===============================

Every entity carries the metadata entry ``permissions``: ``{"project": "<project-uuid>", "owner": "<user-id or null>"}``.

* ``project`` is the entity's **home project**, a project UUID in canonical (lowercase) form. All access checks use it.
* ``owner`` records who created the entity. It is attribution only and grants nothing. Ingested entities have none (``null``).

**Creating.**
A new entity's home project comes from the ``permissions`` entry in the request body, or else from the ``Project`` header.
A create with neither is refused with **400**, for admins too.
The caller needs ``metadata_write`` in that project, and with a header it must be the header's project.
For non-admins the Data API sets ``owner`` to the caller; an admin's entry is kept as sent, so admins may name another owner or none.

**Moving.**
Attaching a ``permissions`` entry with another project moves the entity:

.. code-block:: text

   POST /data-api/v1/entities/<entity-id>/metadata
   {"key": "permissions", "data": {"project": "<destination-project-uuid>"}}

A move needs ``metadata_write`` in both projects.
The entity's current project must lie in the request's scope; the destination is checked against the token alone, so a move from a project-routed web interface can leave the selected project.
The entity keeps its owner unless an admin names a new one.

The ``permissions`` entry cannot be deleted (**400**); move the entity instead.
Entities from before this model, without the entry, are visible only to realm admins without a ``Project`` header.

What a caller sees
====================

* Lists, queries, groupings (the aggregate query), counts, ID indexes and samples of metadata fields contain only entities whose home project is in the request's scope.
  Link traversals in queries do not pass through an entity outside it.
* An entity the caller cannot read is answered with **404**, exactly like an unknown id.
  An entity the caller can read but lacks the right for (for example a delete without ``metadata_write``) is answered with **403**.
  The Storage API follows the same rule.
* Get-or-create (``ensure``) looks for a match only inside the project the new entity would belong to, and needs ``metadata_read`` and ``metadata_write`` there.
* Artifacts shown inline in the browser are sandboxed, so an uploaded HTML or SVG file cannot run scripts with the viewer's session.

Links between entities
========================

* A link may connect entities of different projects, for example a dataset in one project containing a series of another.
* A link has no project of its own; it belongs to its **source**.
* Creating a link needs ``metadata_write`` on the source, which must lie in the request's scope, and ``metadata_read`` on the target, checked against the token alone like a move's destination.
  So within the project selected in the Data view, a user can link to an entity of another project they may read; a target the token cannot read is answered with **404**.
* Deleting a link needs ``metadata_write`` on the source only: whoever may change the source may remove its links, even after losing read access to the target.
* A link is visible to everyone who can read either end.
  The id and link type of the other end are therefore visible even when that entity itself is not; opening it returns **404**.
  A link's properties stay empty for callers who cannot read its source.

Metadata schemas
==================

Schemas are global: every authenticated caller can read them.
A caller with ``metadata_write`` in at least one project (in the header's project, if one is set) may register a schema for a key that does not exist yet, so a workflow can register its own schema at run time.
Replacing or deleting an existing schema requires the realm role ``admin``.

Change events
===============

The WebSocket ``/data-api/v1/ws/events`` delivers only the events the subscriber may read, in the scope resolved when it connects:

* an entity's events reach the readers of its home project; a move also reaches the readers of the project it left, and a delete also reaches the readers of its links' other ends;
* a link's events reach the readers of either end;
* schema events reach every subscriber, as schemas are global.

The connection closes with code ``3000`` when the token expires; clients reconnect with a fresh token, as the Data view does.

Storage API
=============

The Storage API keeps, for each entity, the locations of its stored files, and serves their upload and download.
The Data API keeps no locations of an entity's files; only artifacts (thumbnails, reports) live in the Data API itself, under the metadata rights.

.. list-table::
   :header-rows: 1
   :widths: 55 45

   * - Operation
     - Needs
   * - listing an entity's locations and their files; downloading one file, one location or several entities at once
     - ``data_read`` in the entity's home project
   * - reading the DICOM series an entity holds: its instance list, headers, frames, bulk data, whole instances and rendered images
     - ``data_read`` in the entity's home project
   * - uploading files to an entity
     - ``data_write`` in the entity's home project
   * - registering a location for bytes already in a store
     - realm role ``admin``

For every entity a request names, the Storage API:

#. looks the entity up in the Data API with the caller's token and ``Project`` header (**404** if the caller cannot read it, so ``data_read`` and ``data_write`` only help together with ``metadata_read``),
#. checks the data right in the entity's home project, narrowed by the header as well (**403** if missing),
#. reads or writes the store with the Storage API's own credentials; the caller's token never reaches a store.

A download of several entities fails as a whole if one of them is refused.

The DICOM reads use the entity's first location, in download order, whose store holds a DICOM series.
A PACS store answers them itself.
An S3 store holds a series as one object per instance, named ``<SOPInstanceUID>.dcm`` directly under the location's prefix; the Storage API reads these files in place and serves them as stored, without rendering them.

Stores
******

The stores are configured statically in a registry, a Kubernetes Secret that also holds their credentials.

* **S3 store** -- one bucket and its credentials; the platform ships ``minio`` with the bucket ``kaapana-data``.
  A layout renders each uploaded file's object key from ``entity_id``, ``project_id``, ``project_short_id``, ``metadata.<key>.<field>`` and the file's ``path``; the shipped ``minio`` store uses ``{project_id}/{entity_id}/{path}``.
  Every layout contains ``{entity_id}``, so each entity's files lie under a prefix of their own, and every value must be a single folder name, otherwise the upload is refused with **400**.
  There is no default layout, and a store without one is read-only.
* **Immutability** per S3 store: ``always``, ``never`` or ``optional`` (chosen per upload).
  An immutable object carries a marker in its S3 metadata, and the Storage API never overwrites it: an immutable re-upload of the same bytes counts as written, anything else gets **409**.
  The marker is not an S3 object lock.
* **PACS store** -- the platform ships ``dcm4chee``, which reads and writes the platform's PACS directly over DICOMweb; the PACS's network policy admits the Storage API.
  An upload to it is one DICOM series.
* A store can be limited to a list of projects whose entities it takes uploads for (the shipped stores take all); an upload for another project is refused with **403**.
* **Download precedence** -- a download reads only the entity's locations in its stores of the highest precedence (``minio`` 10 before ``dcm4chee`` 0); downloading one location reads it whatever its store.

**Uploads** always target an existing entity: create the entity in the Data API first, then upload its files.
The Storage API renders the object key from the store's layout and records the location.

**Registering existing data** -- for example DICOM arriving through ingest, or an institution's storage with its own folder layout -- records locations without moving any bytes.
It is restricted to admins.

.. _concepts_data_access_dicomweb:

Viewers and the DICOMweb API
==============================

OHIF and SLIM read DICOM through the DICOMweb API (``/dicomweb-api``, see :ref:`concepts_architecture_dicomweb_api`).
It calls the Data API and the Storage API with the caller's token and ``Project`` header, so the rights and the project scope above apply to the viewers unchanged.
It holds no data and no rights of its own.

.. list-table::
   :header-rows: 1
   :widths: 55 45

   * - Request
     - Needs, in the series' home project
   * - searching studies and series (the viewers' study and series lists)
     - ``metadata_read``
   * - a series' instance list, headers, frames, bulk data, whole instances and rendered instances; a study's instance list
     - ``metadata_read`` and ``data_read``

* A series is found only once its entity carries a **search record**, the metadata entry ``dicomweb``.
  Ingest writes it for each series from the files it received.
  Series that were in the PACS before the upgrade have none until an admin has run the migration (see :ref:`migration_dataapi`).
  An upload through the Storage API alone writes none, so such a series does not appear in the viewers.
* A caller with ``metadata_read`` but without ``data_read`` still finds the studies and series, but reading their instances, headers or frames is answered with **403**, and a study's instance list leaves those series out.
  The shipped project roles hold either both read rights or neither, so this concerns custom roles only.
* An unknown series and one the caller cannot read are both answered with **404**.
  A request for a project in which the caller lacks the right is refused with **403** as a whole, as described above.
* A series held in several projects is one entity per project. A search lists it once; a read uses the oldest of its entities the caller may read.
* The URLs in an answer (``RetrieveURL``, ``BulkDataURI``) lead back to the DICOMweb API, under ``/project/<id>`` for a project-scoped request; they never name the PACS or the Storage API.
* **Saves** from a viewer (STOW-RS) are not served yet: the DICOMweb API only reads and no route takes them, so a save from OHIF or SLIM is refused (see :ref:`concepts_connect_apps_and_data`).

Web interfaces
================

The Data view (``/data-ui``) calls the Data API and the Storage API, and the workflow view (``/workflow-ui``) calls the Data API.
Opened from the portal, both call them under the ``/project/<id>/`` prefix of the selected project and work within that project only, for admins too, so entities without a home project do not appear in them.
Opened directly at ``/data-ui``, the Data view covers every project the caller holds the right in, and creating a dataset there is refused with **400**, because a new entity needs a project.
``/data-ui`` is open to every user; ``/workflow-ui`` is restricted to admins for now.

Workflows and ingest
======================

* :term:`Processing-containers<processing-container>` of a project's workflow authenticate as that project's system user, who holds the role ``principal-investigator`` there.
  The ``data_api`` clients narrow a call only when given ``project=``, as the demo workflow's ``data-api-download`` and ``data-api-upload`` containers do; without it, a call covers every project the system user holds rights in.
  A workflow acts as its project, not as the user who started the run.
* Containers in the services namespace and Python operators inside Airflow act as the ``system`` user, a realm admin.
* Ingest runs inside Airflow as ``system`` and checks no Data API right of the sender.
  The project is the one the series names: the called AE title of a DICOM send, or the project of a DICOMweb upload through dicom-web-filter, which any project member may make, a viewer included.
  Ingest sets each new entity's home project to it, from the project short id the series carries in ``ClinicalTrialProtocolID`` (the ``admin`` project if that id is unknown), and registers the series' PACS location with the Storage API.
  Then it writes the series' search record (see :ref:`concepts_data_access_dicomweb`) to the series' entity in that project, from the files it received, which it takes for the whole series; if that fails, the task fails and Airflow retries it.

Not yet covered
=================

* **DICOM paths outside this model.** Only the viewers' reads go through the DICOMweb API.
  The following still go through dicom-web-filter, which keeps its own series-to-project assignment and checks project membership only, so moving an entity in the Data API does not change them:

  * the reads of the workflow helper (``HelperDcmWeb``): processing-containers fetching their DICOM input, the Datasets view's download, and dicom-init's check at startup;
  * ingest's upload of each series, and deletes of studies and series.

  Two more components reach the PACS directly: the Airflow scheduler mounts the PACS's storage volume for the re-index workflow (``service-re-index-dicom-data``), and admins can open the PACS's own interface and DICOMweb API under ``/dcm4chee-arc``.
* **Sharing** an entity with other projects for reading. Until then, a series sent to several projects becomes one entity per project.
* **Acting as the launching user** inside workflows (Keycloak token exchange).
* **Schema lifecycle**: reserved keys, versions, migrations and retirement of schemas are still open; until then any project writer can register a key that is still free.
  This includes ``dicomweb``, the DICOMweb API's search record, until ingest has registered it, and the schema registered there decides which attributes every search matches; ingest registers it only while there is none and keeps one registered otherwise, so another schema stays until an admin replaces it.
  A project writer can also overwrite the search record of an entity in their project, which changes how that series is found; ingest rewrites the record of each series it receives.
  In a search without a project (admins, members of several projects), the records of the same study or series UID in different projects are merged, so a writer in one project can change what such a search shows for that UID, or make the search fail with more than 1,000 distinct values in one group, the Data API's limit.
* **Deleting stored files**: deleting an entity leaves its files and their locations in the Storage API.
  Locations are kept by entity id, so an entity created later with the id of a deleted one gets the deleted entity's locations.
  Whether one stored object may belong to several entities is open as well; ingest already registers one PACS series for each project's entity.
* **PACS uploads trust the UIDs in the files**: the Storage API does not check that the series named in uploaded DICOM files is new or already the entity's own.
  As the location of a PACS upload covers the whole series, an upload naming the study and series of another project's series makes that series readable through the uploader's entity and adds the uploaded instance to it; DICOMweb uploads through dicom-web-filter trust the UIDs in the same way.
  The PACS files every instance under the UIDs it carries, so such an instance joins the other project's series there: the viewers show it to everyone who reads that series.
  Until this is decided, an operator can switch uploads off for a PACS store with ``uploads: false`` in the store registry; the shipped ``dcm4chee`` store has ``uploads: true``, though no shipped workflow uploads to it.
