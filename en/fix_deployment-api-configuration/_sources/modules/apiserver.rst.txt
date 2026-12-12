API Server
=========

The APIServer module provides HTTP microservices with authentication, task queueing, and UI generation.

REST authentication configuration
---------------------------------

Set all three environment variables for the server process before startup:

* ``AFL_API_JWT_SECRET_KEY``: a randomly generated signing secret of at least
  32 bytes, separate from the login password. Share it only between workers
  that should accept the same tokens.
* ``AFL_API_USERNAME``: the one configured login identity for this server.
* ``AFL_API_PASSWORD``: a strong, unique password for that identity.

Inject these settings from a deployment secret store; do not put them in
driver configuration, checked-in scripts, or browser assets. A partial or
invalid set raises an error during APIServer construction. With all three
unset, the server logs a startup warning and returns HTTP 503 for login and
JWT-protected routes. Existing public routes, including ``/is_server_live``,
remain available. A liveness response does not mean authentication is ready.

``POST /login`` still accepts JSON with ``username`` and ``password`` and
returns ``{"token": "..."}`` on success. Tokens expire 15 minutes after issue;
clients must log in again after expiry. They are sent as
``Authorization: Bearer <token>``. Changing the signing key invalidates
tokens signed with the previous key. This change does not add authentication
to routes that were previously public. Use appropriate network restrictions
and protect credentials and tokens in transit; do not expose the service
directly to an untrusted network.

Python callers can use ``client.login(username, password=password)`` or
``Client(host, username=username, password=password)`` using values from a
secret store. Alternatively, inject ``AFL_CLIENT_PASSWORD`` into the caller
environment and use ``client.login(username)``. An explicit password takes
precedence. Existing positional ``populate_commands`` usage is unchanged.
Client construction without ``username`` still does not log in. Clients that
use a fixed or mismatched username, including browser UIs, must be migrated
to supply the configured credentials before they can use protected routes.

.. toctree::
   :maxdepth: 1

   ../_autosummary/AFL.automation.APIServer
