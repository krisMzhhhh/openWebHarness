"""Phase-2 placeholder: ``K8sBackend`` for ``kubernetes-sigs/agent-sandbox``.

Not wired in phase 1. Nothing here imports a Kubernetes client: swapping the
slot means implementing ``RuntimeBackend`` and keeping its guarantees (one
launch per user, volumes never deleted, only managed workload touched).
"""

from __future__ import annotations

from app.presets.schemas import ContainerLaunchSpec
from app.runtime.base import (
    LOG_TAIL_LINES,
    Endpoint,
    ManagedContainer,
    ManagedVolume,
    RuntimeBackend,
    VolumeMeasurement,
)


class K8sBackend(RuntimeBackend):
    """Reserved adapter. Phase 1 always uses ``DockerBackend``."""

    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def read_tail_logs(self, user_id: str, lines: int = LOG_TAIL_LINES) -> str:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def stop(self, user_id: str) -> None:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def remove(self, user_id: str) -> None:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def list_managed(self) -> list[ManagedContainer]:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def list_managed_volumes(self) -> list[ManagedVolume]:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def measure_volume(
        self, user_id: str, *, image: str, timeout: float = 30.0
    ) -> VolumeMeasurement:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def delete_volume(self, user_id: str) -> None:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")

    async def ping(self) -> None:
        raise NotImplementedError("K8sBackend is a phase-2 adapter")
