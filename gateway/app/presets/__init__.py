"""Role presets and the read-only launch spec handed to the runtime layer.

This package must not import ``docker`` or the ``User`` table. ``PresetInjector``
turns a role directory into a ``ContainerLaunchSpec``.
"""

from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.presets.schemas import ContainerLaunchSpec, RolePreset

__all__ = [
    "ContainerLaunchSpec",
    "PresetInjector",
    "PresetManager",
    "RolePreset",
]
