"""Repo root stub — the control plane lives under ``gateway/``.

The gateway runs as a container in the compose stack, on the same Docker
network as the user containers it dials by name (``deploy/docker-compose.dev.yml``).
Offline tests run from ``gateway/``::

    uv sync --extra dev
    uv run pytest
"""


def main() -> None:
    print("OpenWebHarness gateway package is under gateway/. See README.md.")


if __name__ == "__main__":
    main()
