"""ASGI entry point: ``uvicorn minirew.server.asgi:app`` (and ``minirew serve --dev``).

One module-level app, built from :func:`~minirew.server.settings.ServerSettings.resolve`,
which reads ``MINIREW_API_BIND``/``MINIREW_API_PORT``/``MINIREW_API_ROOT``/
``MINIREW_API_TOKEN`` plus the config file's ``[api]`` section.  That is what makes a
reloading ``--dev`` run - uvicorn needs an import string - and a systemd unit that skips
``minirew serve`` and calls uvicorn directly both work off the same configuration:

.. code-block:: ini

    [Service]
    Environment=MINIREW_API_TOKEN=...
    ExecStart=uvicorn minirew.server.asgi:app --host 127.0.0.1 --port 8080
"""

from __future__ import annotations

from .app import create_default_app

#: The ASGI application uvicorn serves.
app = create_default_app()
#: Some deployers and WSGI-to-ASGI wrappers look for this name instead.
application = app

__all__ = ["app", "application"]
