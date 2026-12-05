"""Repo root stub — the control plane lives under ``gateway/``.

Run the Layer-1 gateway from ``gateway/``::

    uv sync --extra dev
    uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8080
"""


def main() -> None:
    print("OpenWebHarness gateway package is under gateway/. See README.md.")


if __name__ == "__main__":
    main()
