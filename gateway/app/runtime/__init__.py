"""Runtime adapters: the ``RuntimeBackend`` slot and its phase-1 Docker backend.

``base.py`` is the pure abstraction (no ``docker`` import); ``docker-py`` is
imported only by ``docker_backend.py`` and lazily by ``docker_probe.py``.
``routes/`` and ``proxy/`` reach containers through an injected backend
instead. Import the submodules directly (``app.runtime.base``); this package
intentionally re-exports nothing so the slot stays cheap to import.
"""
