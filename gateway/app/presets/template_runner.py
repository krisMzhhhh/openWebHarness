"""Phase-2 placeholder: admin template containers ``dsh-template-<role>``.

Not wired in phase 1. The stub imports neither ``docker`` nor the runtime
backend, so the presets package stays a pure compiler.
"""

from __future__ import annotations


class TemplateRunner:
    """Reserved. Snapshot publish and ``/t/<role>/`` land in phase 2."""

    async def launch(self, role: str) -> None:
        raise NotImplementedError("TemplateRunner is a phase-2 adapter")
