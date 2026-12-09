"""Shared runtime singleton for the addon."""

from __future__ import annotations

from .runtime import make_runtime
from .scene_actions import ensure_studio, register_scene_actions

_RUNTIME = None


def get_runtime():
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = make_runtime()
        register_scene_actions(_RUNTIME)
    return _RUNTIME


def prepare_studio():
    ensure_studio()
    return get_runtime()
