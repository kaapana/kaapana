.. _extension_manager:

==========================================
Managing Extensions with Extension Manager
==========================================

The Kaapana Extension Manager is a UI component that allows users to discover,
install, and uninstall extensions from OCI registries without leaving the
Kaapana interface. It is organized into three tabs — **Catalog**,
**Extensions**, and **Repositories** — for browsing available extensions,
managing installed ones, and registering the OCI repositories that host them.
This guide walks through registering a repository, browsing the catalog, and
managing installations.


The Default Repository
----------------------

Every online platform registers the repository ``kaapana-default`` when the
Extension Manager starts. It points to ``https://<registry>/extensions``, where
``<registry>`` is the registry the platform was deployed from. The Extension
Manager uses the registry credentials of the deployment to access it.

- The repository is created again on the next start of the Extension Manager
  if it is missing. Its URL and credentials are reset to the deployment values.
  Changes to the URL or the credentials in the **Repositories** tab are
  therefore lost on the next start.
- The name ``kaapana-default`` is reserved. A repository that you add with
  this name is changed into the default repository on the next start.
- Do not rename the repository. On the next start, a second repository with
  the same URL is created.
- If you delete the repository, the extensions installed from it stay
  installed and are detached, see `Removing a Repository`_. After the next
  start, the repository exists again, but it does not take over the detached
  extensions.
- The URL uses HTTPS. If the platform was deployed with
  ``kaapanactl.sh --plain-http``, it uses HTTP.
- The default repository does not work if the registry is called ``localhost``
  or ``127.0.0.1``, for example ``localhost:5000``. Inside the pod of the
  Extension Manager, ``localhost`` is the pod itself and not the server. Build
  the platform with ``--default-registry "<node-ip>:5000"``, where ``<node-ip>``
  is the IP address of the server. A hostname that the cluster resolves to the
  server works as well.
- A local Docker registry on the same server as the cluster must run on the
  host network (``docker run --network host``). On a MicroK8s server, pods could
  not reach a registry that Docker published with ``-p 5000:5000`` on the IP
  address of the server. See :ref:`Build With Local Registry <build>`.
- In offline mode, no default repository is registered.


Adding a Repository
--------------------

Before any extensions can be installed, the OCI repository that hosts them must
be registered with the Extension Manager.

1. Open the **Extension Manager** in the Kaapana UI.
2. Navigate to the **Repositories** tab and click **New Repository**.
3. Fill in the repository details:

   - **Name** — a display name for the repository
   - **Repository URL** — the URL of the OCI repository
     (e.g. ``https://registry.example.com/kaapana/extensions``)
   - **Description** — an optional free-text description
   - **Username** and **Password / Access token**, if the repository requires
     authentication

.. image:: /img/extension_manager_add_repository_light.png
   :alt: New repository dialog in the Extension Manager

4. Click **Add Repository**. The Extension Manager verifies the connection and
   lists the repository.

Once a repository is registered, the Extension Manager can query it
for new and updated extensions.


Browsing the Extension Catalog
--------------------------------

All extensions available across registered repositories are listed in the
**Catalog** tab of the Extension Manager. The catalog header shows the number
of registered repositories and the total number of available extensions, and
can be filtered using the **Search catalog** field or the **Repositories**
dropdown. Click **Fetch from OCI Repositories** to refresh the catalog with
the latest extensions and versions from all registered repositories.

.. image:: /img/extension_manager_browse_catalog_light.png
   :alt: Extension Catalog view in the Extension Manager

Each extension card shows:

- Name and maintainer
- Repository URL it was fetched from
- Number of available versions and the latest version

Click on an extension to view its full manifest details.


Installing an Extension
------------------------

1. In the **Catalog** tab, find the extension you want to install.
2. Select the desired version.
3. Click **Install**.

The Extension Manager pulls the extension archive from the registry and registers
its contents with Kaapana. For ``workflow-v1`` content, the Airflow DAG becomes
available immediately after installation and can be triggered from the Kaapana
workflow interface.

.. note::

   Installing a workflow extension does not pull processing container images.
   Container images referenced in the DAG are pulled from their respective
   registries at the time the workflow is first triggered.


Uploading an Extension
-----------------------

An extension can also be added without a registry, for example on a platform
without internet access. Uploading only stores the extension. It does not
install it.

1. Build the archive with ``extensionctl build ./my-extension``.
2. In the **Catalog** tab, click **Upload extension**.
3. Choose the ``.tar.gz`` archive and click **Upload**.
4. Install the extension from its catalog entry like any other extension.

The archive can be at most 100 MB. Uploaded extensions are stored in a local
OCI registry that ships with the platform, and they are listed under the
built-in **Upload** repository. They stay there until they are removed, also
after the extension is uninstalled.

To remove an upload, open its catalog entry and click **Remove upload**. This
only takes it out of the catalog. An installed extension stays installed and
can still be uninstalled.

An extension that is installed from one repository, the Upload repository
included, cannot be installed from another repository until it is uninstalled.


Uninstalling an Extension
--------------------------

1. In the **Extensions** tab, find the installed extension.
2. Click **Uninstall**.

The Extension Manager removes the extension's contents from Kaapana. For
``workflow-v1`` content, the DAG is removed from Airflow. Workflow runs that
are already in progress are not affected.


Updating an Extension
----------------------

The Extension Manager does not automatically update installed extensions. To
update to a newer version, install it from the repository the extension was
installed from. The extension is updated in place, and its workflows keep
their IDs and runs. Older versions cannot be installed over a newer one.

A detached extension cannot be updated. Uninstall it, then install the new
version from a registered repository.


Removing a Repository
----------------------

1. In the **Repositories** tab, find the repository.
2. Click **Remove** and confirm.

The repository no longer appears in the catalog, and its stored credentials
are deleted. Extensions installed from it are not uninstalled:

- They stay installed and are shown as **Detached** in the **Extensions** tab.
  The name and URL of the removed repository are still shown.
- They can be uninstalled, but not updated.
- Adding the same repository again does not take them over. To install the
  extension from that repository, uninstall the detached extension first.

If an extension from the repository is still being downloaded or updated, the
confirmation says so. Removing the repository anyway makes that download or
update fail, and the extension can then be uninstalled. An update that already
downloaded the new version finishes, and the extension is detached.