.. _migration_guide_0.8:

Migration from Version 0.7.x to 0.8.x
*************************************

.. note::

   0.8.0 is not released yet. This page describes only the changes known so far.

Migration runs during ``deploy`` when the version recorded in ``<FAST_DATA_DIR>/version`` is 0.7.x.

Before you start
================

- **Back up your data directories**, the upgrade does not back them up for you. Keycloak migrates
  its database on the first start, and an older Keycloak cannot use it afterwards. Undeploy the
  platform (``./kaapanactl.sh deploy --undeploy``) first, then copy the directories:

  .. code-block:: bash

     sudo cp -a <FAST_DATA_DIR> /path/to/backup/fast
     sudo cp -a <SLOW_DATA_DIR> /path/to/backup/slow   # skip if same as fast

- Check your current version (should read ``0.7.x``):

  .. code-block:: bash

     cat <FAST_DATA_DIR>/version

Keycloak
========

0.8.0 updates Keycloak to 26.8.4. Since Keycloak 26.8.2, the Admin API accepts only tokens with
the ``kc-admin-api`` client scope. The ``kaapana-admin`` client of 0.7.0 and 0.7.1 lacks it.

- **With the migration** (you answer ``yes`` at the migration prompt), the deployment repairs the
  ``kaapana-admin`` client automatically. No admin password is required.
- **Without the migration** (``--no-migration``, or ``skip`` at the prompt), the repair needs the
  current Keycloak admin password. Deploy with ``--set-keycloak-admin-password`` and enter the
  current admin password. Otherwise the Keycloak bootstrap job fails with *Admin authentication
  failed*. See :ref:`Keycloak admin password <keycloak_admin_password>`.
- **From 0.7.2**, Keycloak is already on 26.8.4 and the client was repaired during the update to
  0.7.2. Nothing else is needed.

See :ref:`service_to_service_auth` for how the repair works.

Troubleshooting
===============

- **Roll back:** restore the backup taken in `Before you start`_ and deploy 0.7.x again.
