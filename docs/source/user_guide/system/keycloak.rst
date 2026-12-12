.. _keycloak:

Keycloak
^^^^^^^^^^

Keycloak is an open source identity and access management solution that we integrated in our platform for identity and access management. 
It can be accessed via *System* tab in the web interface.

.. _keycloak_groups:

Kaapana user groups
*********************
Access to platform features is segmented into three user groups:


**kaapana_user**:
Members of this group inherit the `user` role. 
The role `user` grants access to all features within the `Workflows Management System` except for the `Instance Overview`. 
Additionally, their access to `OpenSeach` and `MinIO` is limited to project specific data.

**kaapana_project_manager**: 
Members of this group inherit the `project-manager` and `user` roles. 
The role `project-manager` grants full access to the :term:`project`-managing API of Kaapana.
Users with this role can use all functionalities under :ref:`System>Projects <projects>`.

**kaapana_admin**: 
Members of this group inherit the roles `user`, `project-manager` and `admin`.
The `admin` role grants unrestricted access to all platform features and all projects.

.. _how_to_create_a_user:

How to create a new user
*************************

1. Navigate to Keycloak and log in as the ``admin`` user (see :ref:`Keycloak admin password <keycloak_admin_password>` for how the password is set).
2. In the Keycloak menu navigate to the `Users` tab.
3. Click on `Add user`.
4. Fill in the required fields `Username`, `Email`, `First Name` and `Last Name`.
5. You should join one of the :ref:`keycloak groups <keycloak_groups>` above.
6. Click `Create`
7. Change to the `Credentials` tab of the new user and set a password.

.. note::

   Upon first login any user is automatically added to a default project.
   The default name of this project is *public* and the default role is set to *scientist*.
   This behavior is :ref:`configurable <configure_default_proejct>`.

.. _configure_default_proejct:

Configuration of the default project
--------------------------------------

Project name and project role are configured in the configmap :code:`defaultProject.yaml` in the Keycloak helm-chart.
You can either adjust :code:`config.json` inside this configmap before deploying the platform or 
in a running platform by changing the configmap :code:`default-project-role-user-mapping` via the Kubernetes Dashboard.
If you do the latter you have to delete the Keycloak pod for your changes to become active.

Either way, the corresponding project and the role have to exist in the platform.
You can define a list of initial projects and roles that will be created during platform deployment in :code:`configmap.yaml` in the access-information-interface-chart.

You can also fully disable this feature.
This can be done before building the platform by configuring the file :code:`kaapana-realm.json` in the keycloak-setup-chart.
Just remove :code:`first-login-listener` from the list :code:`eventsListeners`.
Alternatively, you can always disable this feature in a running platform in the Keycloak admin console under *Realm settings > Events*.

The events listener :code:`first-login-listener` will map any user during its first login to the default project.

Authorization
***************

Traefik directs every request through an authorization middleware, which in turn forwards the request to an authorization server. 
This server consults the Policy Decision Point (PDP) to determine whether the user has the requisite permissions for the request. 
For our Policy Decision Point (PDP), we deploy `Open Policy Agent (OPA) <https://www.openpolicyagent.org/docs/latest/http-api-authorization/>`_.


Connecting an Active Directory
********************************

In order to connect to an active directory go to the tap **User Federation**.
Depending on your needs select *ldap* or *kerberos*.
The necessary configuration you should be able to get from your institution.
If everything is configured correctly you are able to login with the credentials from the Active Directory.

Allowing access to an external LDAP server
------------------------------------------

By default Keycloak can only reach addresses inside the cluster, so logins and
user synchronization against an external LDAP server hang. To open LDAP
(port 389) and LDAPS (port 636) to your LDAP servers, list them in the
``kaapanactl.sh`` configuration and redeploy:

.. code-block:: bash

   KEYCLOAK_LDAP_EGRESS_CIDRS="10.20.30.40/32,10.20.31.0/24"

Give IP addresses in CIDR notation, with ``/32`` for a single server. This
setting does not accept host names. If one host name points to several servers,
list the IP address of each of them.

In Keycloak's LDAP settings under **User Federation**, use a connection URL with
``ldaps://`` or turn on *StartTLS*. Otherwise passwords are sent unencrypted.
In the connection URL, use the host name that the server's certificate is
issued for.

Keycloak must trust the LDAP server's certificate, otherwise the connection
fails with ``SSLHandshakeFailed``. If the certificate is issued by an internal
certificate authority, put that CA in a PEM file and add it to the
``kaapanactl.sh`` configuration. Several CAs can be concatenated into one file:

.. code-block:: bash

   KEYCLOAK_LDAP_CA_FILE="/path/to/ldap-ca.crt"

.. _keycloak_admin_password:

Administrative access and credentials
*************************************

Kaapana's Keycloak setup has an **admin account** and two internal **service
clients**:

* The **admin account** - the ``admin`` user of the *master* realm. This is the
  human login for the Keycloak admin console and has full administrative rights.
  It is the credential you use to manage users, groups and clients by hand.
* The **kaapana-admin** and **kaapana-service** clients - credentials the
  platform uses internally, the first to configure Keycloak during deployment
  and the second for runtime user and group lookups. You never log in with
  these; they are kept separate from the admin account and from each other, and
  are described under :ref:`service_to_service_auth`.

As an operator you mainly manage the admin password.

Setting the admin password
--------------------------

Every deployment with :term:`kaapanactl` sets the password of the ``admin`` user
in the *master* realm:

* **Without a flag** a new random password is generated.
* **With** ``--set-keycloak-admin-password`` you are prompted for one. Leave the
  prompt empty to generate a random password instead. The flag needs an
  interactive terminal and is rejected under ``--quiet``.

An entered password is used as-is and is **not** checked against any password
policy, so make sure it meets your own requirements. A generated password is
policy-compliant (at least 8 characters with an upper-case letter, a lower-case
letter, a digit and a special character) and is marked temporary, so it must be
changed on the first login.

In every case the resulting password is **printed once at the end of the
deployment**. Note it down, especially a randomly generated one, as that is the
only copy you get. Because it is printed to the terminal, it also lands in any
captured deploy output (CI logs, ``tee``); treat that output as sensitive.

.. warning::

   Because every deployment sets the password, a redeployment *without*
   ``--set-keycloak-admin-password`` replaces the admin password with a new
   random one. A password you set earlier (on the command line, in the Keycloak
   UI or with :ref:`set-keycloak-admin-password <set_keycloak_admin_password>`)
   is then lost. To keep a fixed password across deployments, pass the flag and
   enter the same password on every deploy.

.. _set_keycloak_admin_password:

Changing the admin password
---------------------------

You can change the admin password at any time, with no further effect on the rest
of the platform. There are two ways:

* **In the Keycloak UI** as the ``admin`` user in the *master* realm.
* **With kaapanactl** by running ``./kaapanactl.sh set-keycloak-admin-password``
  on a running platform. It prompts for the new password (an empty entry
  generates a random one), applies it without a redeployment, and prints it. This
  goes through the internal kaapana-admin client, so the current admin password
  is not required.

A password that was generated automatically is temporary and should be replaced
with one of your own.

.. warning::

   A password set here lasts only until the next deployment. A deploy *without*
   ``--set-keycloak-admin-password`` regenerates a random one. If you need a
   stable password, pass the flag and enter the same one on every deploy.

Rotating service secrets
------------------------

The ``kaapana-service``, ``system-user`` and OIDC client secrets are regenerated
on every deployment and written into Keycloak by the setup job. The platform
manages them for you - there is no need to rotate or copy them by hand.

.. _keycloak_brute_force:

Locked accounts after failed logins
***********************************

Keycloak's brute force detection is on in the ``kaapana`` realm (platform logins)
and in the *master* realm (Keycloak admin console). After failed logins it locks
an account for a while, never for good:

* After 30 failed logins the account is locked for 1 minute, and every further
  failed login locks it again. The lockout grows by 1 minute per 30 failures, up
  to 15 minutes.
* Two failed logins less than one second apart lock the account for 1 minute.
* A successful login, or 12 hours without a failed one, resets the count.

While an account is locked, every login fails with *Invalid username or
password*, even with the correct password.

To unlock an account before its lockout ends:

#. Log in to the Keycloak admin console as the ``admin`` user.
#. Select the realm of the account (``kaapana`` for platform users).
#. Open *Users* and select the user.
#. Switch off *Temporarily locked*. The account is unlocked at once.

A locked ``admin`` user of the *master* realm is free again once its lockout ends.

Platform services log in with a password as the user ``system`` and, per project,
as ``<project>-system-user``. Anyone who reaches the login page can lock these
users with wrong passwords and keep them locked as long as they go on; meanwhile
workflows and other services that need them fail. Unlock them as above. A
deployment also unlocks ``system``, as it sets its password anew.

These services often log in as the same user at the same moment. By default,
Keycloak refuses a login while another login of the same account is still being
checked, so the platform's Keycloak allows parallel logins (option
``allowConcurrentRequests`` of the brute force detector, set in the keycloak
chart). Failed logins still count toward a lockout.

To change the numbers, set the values under ``keycloak.brute_force`` in the
keycloak-setup chart's
``services/kaapana-admin/keycloak/keycloak-setup/keycloak-setup-chart/values.yaml``
before building the platform. The setup job applies them to both realms on every
deployment, so changes made in the admin console under *Realm settings > Security
defenses > Brute force detection* last only until the next one.

Adding your own Keycloak client
*******************************

To integrate your own application, register an additional client in the
``kaapana`` realm. There are two ways:

* **In a running platform** - log in to the Keycloak admin console, select the
  ``kaapana`` realm, and create the client under *Clients > Create client*.
  Choose the OAuth2 flow your application needs and, for a confidential client,
  read its secret from the *Credentials* tab.
* **Persisted across rebuilds** - add a client definition as a JSON file under the
  keycloak-setup chart's realm objects directory
  (``services/kaapana-admin/keycloak/keycloak-setup/keycloak-setup-chart/realm_objects/``)
  and list it in that chart's ``realm-objects-configmap.yaml`` before building the
  platform. The setup job applies it on every deploy. The existing JSON files in
  that directory show the expected structure.

To call Kaapana's APIs from your client, see the *Client access to Kaapana APIs*
section on the :ref:`Access Control <access_control_root>` page.