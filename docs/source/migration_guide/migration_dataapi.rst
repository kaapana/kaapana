.. _migration_dataapi:

Migration of Existing Data to the Data API
******************************************

After the upgrade, the viewers OHIF and SLIM read DICOM through the :term:`DICOMweb API<dicomweb-api>`.
It shows only series that have an entity and a search record in the :term:`Data API<data-api>`.
Ingest writes both for every series it receives after the upgrade.
**Series received before the upgrade are invisible in OHIF and SLIM until the migration on this page has run.**

Nothing is lost:

* the data stays in the PACS;
* the migration deletes nothing;
* the :ref:`Datasets view<datasets>` and the workflows still use OpenSearch (the search index behind the Datasets view) and :term:`dicom-web-filter`, as before.

Admins run the migration (`Before you start`_, `Run the migration`_).
All users can read `What is migrated`_ and `What changes for users`_.

Terms used on this page:

.. list-table::
   :widths: 20 80

   * - Entity
     - The Data API's record of one series in one project. A series held in several projects has one entity per project.
   * - Search record
     - The metadata entry ``dicomweb`` of the entity. OHIF and SLIM find a series by it (see :ref:`concepts_data_access_dicomweb`).
   * - Data view
     - The web interface of the Data API, under **Experimental → Data** (see :ref:`experimental_data_api`).

Before you start
================

- Deploy the new version as usual (see :ref:`deployment`).
  The new version of kaapana-backend must be running: the migration reads the datasets through a route that only the new version has.
- Make sure at least one series was received after the upgrade.
  With its first series, ingest registers two metadata schemas, the declared forms of two metadata entries, which the migration needs.
  Without them the migration stops with a message before it writes anything.
- Run the migration at a quiet time.
  Do not send a series to the platform again while the migration runs: ingest and the migration can overwrite each other's results for that series.

Run the migration
=================

The migration is the :term:`DAG<dag>` ``service-migrate-pacs-to-data-api``.
An admin starts it by hand in Airflow.

1. As an admin, open **System → Airflow**.
2. Find the DAG ``service-migrate-pacs-to-data-api`` and trigger it.
   The trigger form shows its two parameters:

   .. list-table::
      :header-rows: 1
      :widths: 15 20 65

      * - Parameter
        - Default
        - Meaning
      * - ``projects``
        - empty (all projects)
        - Short ids of the projects the run writes in. You find a project's short id under **System → Projects**.
      * - ``limit``
        - empty (no limit)
        - The most series one run writes to. A series the run writes nothing to does not count.
          Without a limit, one run goes over all series. Set a number for a trial run or to bound a run.

3. When the run has finished, open the log of its task. The log ends with a report (see `The report`_).
4. Start the DAG again as often as needed, for example after a run with a ``limit``, or after you fixed the cause of a failure.

Repeating a run
---------------

A run keeps nothing from earlier runs.
Every run looks at every series again: it first asks the PACS for the series' instance list, then writes only what is missing.
It deletes nothing and tries failed or incomplete series again, so it is safe to repeat.

This costs time even when everything is migrated: about one hour per 100,000 migrated series.
A repeat run over 176 series on a test platform took about 40 ms per series, with four series at a time.

The report
----------

The report at the end of the log gives counts for series and datasets, and these lists, each naming up to 100 entries:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - List
     - Contains
   * - "Series incomplete, the old stores lack what is named"
     - Each incomplete series, with what the old stores lack for it.
   * - "Series mapped, but the PACS has no instance of them, nothing written"
     - Series that dicom-web-filter still assigns to a project, but the PACS no longer holds. Nothing is written for them. This is no failure.
   * - "Failures"
     - Each series that failed, with the reason.
   * - "Datasets left for a later run, their members unresolved"
     - Each dataset left for a later run, with the reason (see `Datasets`_).
   * - "Dataset failures"
     - Each dataset that failed, with the reason.

A run with a failure ends as failed in Airflow.
That alone does not mean that nothing was migrated: the report shows what the run did.

What is migrated
================

No DICOM file is downloaded or copied. The images stay in the PACS.

Series
------

For each series, the migration writes what is missing of:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Item
     - Notes
   * - An entity in every project the series belonged to
     - The admin project gets one only when the series belonged to no other project.
   * - The PACS location
     - Where the series lies in the PACS.
   * - The search record
     - What OHIF and SLIM find the series by.
   * - The series metadata
     - Copied from the series' document in OpenSearch.
       This includes custom tags and the time the series first arrived.
   * - The thumbnail
     - Copied, not created anew.
   * - The validation result
     - Error and warning counts, the time of validation and the HTML report. Copied, not created anew.

A series that the PACS no longer holds gets nothing, and the report lists it.

Datasets
--------

* Every dataset of the old :ref:`Datasets view<datasets>` becomes a dataset in the Data view, in the same project, with its series linked to it.
  A dataset that the migration creates appears as a top-level dataset.
  If the project already has a dataset of the same name, for example one that ingest created, that dataset is used and stays where it is.
* A **private** dataset becomes a **project** dataset named ``<name> (<username>)``.
  All members of the project can see it.
  Its former user becomes its owner, if the user still exists; an owner has no extra rights.
  How private datasets will work in the Data API is still to be decided.
* A series of a dataset that belongs to another project is linked across projects.
  A user sees such a series only if they may read it in its own project.
* A series that is no longer on the platform (assigned to no project, or not in the PACS) is listed as missing.

A run migrates a dataset only once it has settled all the dataset's series.
Until then it leaves the dataset for a later run, and the report says why. For example:

* a ``limit`` kept the run from some of its series;
* ``projects`` leaves out a project that holds some of its series;
* a run for the admin project alone leaves the admin project's datasets waiting, because their series belong to other projects.

Datasets do not count for ``limit``.

A later run puts back what users changed on a migrated dataset in the Data view in the meantime:
a removed series is linked again, and a renamed dataset is created again under its old name.
**Finish the migration before users reorganise migrated datasets.**

Every migrated dataset carries a metadata entry ``migration-report``. It holds:

* when a run last changed the dataset;
* its former name, access level and owner, and when it was created and last updated;
* how many series it listed, and how many were linked;
* the series outside the project;
* the missing series.

What changes for users
======================

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Where
     - What changes
   * - OHIF and SLIM
     - Series received before the upgrade appear once the migration has run.
   * - OHIF and SLIM in the admin project
     - The admin project shows only its own data, no longer the data of every project.
   * - Search in OHIF and SLIM
     - Study and patient attributes, such as accession number, study time and patient sex, are those the PACS holds for the study, as before the upgrade.
   * - Data view: series without an OpenSearch document
     - Such a series gets no metadata and no thumbnail. It still shows in OHIF and SLIM, and the report lists it.
   * - Data view: validation results
     - A migrated result lacks the slice totals and completeness details that a series received after the upgrade has.
   * - Data view: datasets
     - A formerly private dataset is named ``<name> (<username>)`` and is visible to all members of the project (see `Datasets`_).
   * - Data view: admin project datasets
     - The old ingest put every series also into a dataset of the admin project. These datasets are migrated too.
       Almost all their series count as outside the project.
   * - Data view: changes to migrated datasets
     - Until the migration is finished, a later run undoes the removal of series and the renaming of datasets (see `Datasets`_).
