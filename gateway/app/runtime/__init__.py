"""Runtime adapters — home of the ``RuntimeBackend`` that Layer 4 will add.

``docker-py`` is imported only from inside this package; ``routes/`` and
``proxy/`` reach Docker through an injected probe or backend instead.
"""
