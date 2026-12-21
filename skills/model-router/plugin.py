"""Model Router: one contextual model router for the owner's own rules.

The extension registers a single model router and nothing else: no tools, routes,
settings sections, widgets or background work. All decision logic lives in
``contextual_router``; this file only hands it to the host.

PluginAPI 2.8 calls used: ``register_model_router`` (permission ``model_router``),
``ask_model`` (``ask_model``), ``read_source`` (``read_sources``) and, from the
always-available set, ``log``. Stop reaches the router as the typed ``stopped`` error
of a host call, so no stop state is polled. There is no network, file or process
access, and no provider key is requested.
"""

from __future__ import annotations

from typing import Any

try:  # Loaded as a package by extension_loader (submodule_search_locations).
    from . import contextual_router as router
except ImportError:  # Direct import (tests, tooling): resolve the sibling file.
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location(
        "model_router_contextual_router", _pathlib.Path(__file__).resolve().parent / "contextual_router.py")
    assert _spec is not None and _spec.loader is not None
    router = _util.module_from_spec(_spec)
    _spec.loader.exec_module(router)


def register(api: Any) -> None:
    api.register_model_router(
        router.ROUTER_NAME,
        router.make_handler(api),
        title=router.ROUTER_TITLE,
        description=router.ROUTER_DESCRIPTION,
        timeout_sec=router.ROUTER_TIMEOUT_SEC,
    )
