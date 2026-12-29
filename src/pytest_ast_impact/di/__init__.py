"""Pluggable dependency-injection adapter registry and `entry_points` discovery."""

from __future__ import annotations

import importlib.metadata
import logging
from collections.abc import Sequence
from typing import cast

from pytest_ast_impact.config import ConfigError, DIConfig
from pytest_ast_impact.di.adapters import (
    DependencyInjectorAdapter,
    FastAPIAdapter,
    InjectorPunqAdapter,
    PytestPluginsAdapter,
    SubtypeAdapter,
)
from pytest_ast_impact.di.base import AnalysisContext, DIAdapter, DIEdge

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "pytest_ast_impact.di_adapters"


class DIAdapterError(RuntimeError):
    """Raised when a DI adapter fails to load, initialize, validate, or execute."""


BUILTIN_ADAPTERS: dict[str, type[DIAdapter]] = {
    "subtype": SubtypeAdapter,
    "fastapi": FastAPIAdapter,
    "dependency_injector": DependencyInjectorAdapter,
    "injector_punq": InjectorPunqAdapter,
    "pytest_plugins": PytestPluginsAdapter,
}


def discover_adapters() -> dict[str, DIAdapter]:
    """Instantiate built-in DI adapters and load third-party `entry_points` adapters."""
    registry: dict[str, DIAdapter] = {name: cls() for name, cls in BUILTIN_ADAPTERS.items()}

    discovered = sorted(
        importlib.metadata.entry_points(group=ENTRY_POINT_GROUP),
        key=lambda ep: ep.name,
    )
    for ep in discovered:
        try:
            loaded = ep.load()
        except Exception as exc:
            raise DIAdapterError(f"DI adapter '{ep.name}' failed to load: {exc}") from exc

        try:
            needs_init = isinstance(loaded, type) or (
                callable(loaded) and not callable(getattr(loaded, "extract_edges", None))
            )
        except Exception as exc:
            raise DIAdapterError(f"DI adapter '{ep.name}' failed to load: {exc}") from exc

        if needs_init:
            try:
                adapter_obj = loaded()
            except Exception as exc:
                raise DIAdapterError(f"DI adapter '{ep.name}' failed to initialize: {exc}") from exc
        else:
            adapter_obj = loaded

        try:
            has_extract = callable(getattr(adapter_obj, "extract_edges", None))
        except Exception as exc:
            raise DIAdapterError(f"DI adapter '{ep.name}' failed to load: {exc}") from exc

        if not has_extract:
            raise DIAdapterError(
                f"DI adapter '{ep.name}' is invalid: missing callable extract_edges()"
            )

        adapter = cast(DIAdapter, adapter_obj)
        try:
            adapter_name = getattr(adapter, "name", ep.name)
        except Exception as exc:
            raise DIAdapterError(f"DI adapter '{ep.name}' failed to load: {exc}") from exc

        if not isinstance(adapter_name, str) or not adapter_name:
            logger.warning(
                "DI adapter entry point '%s' has non-string adapter.name %r; "
                "registering under '%s'.",
                ep.name,
                adapter_name,
                ep.name,
            )
        elif adapter_name != ep.name:
            logger.warning(
                "DI adapter entry point '%s' has mismatched adapter.name '%s'; "
                "registering under '%s'.",
                ep.name,
                adapter_name,
                ep.name,
            )

        if ep.name in registry:
            logger.info(
                "DI adapter '%s' from entry points overrides built-in adapter.",
                ep.name,
            )
        registry[ep.name] = adapter

    return registry


def resolve_active_adapters(cfg: DIConfig) -> list[DIAdapter]:
    """Resolve the ordered list of active DI adapters for the given `DIConfig`."""
    if not cfg.enabled or not cfg.adapters:
        return []

    registry = discover_adapters()
    if "auto" in cfg.adapters:
        return list(registry.values())

    active: list[DIAdapter] = []
    seen: set[str] = set()
    for name in cfg.adapters:
        if name not in registry:
            available = ", ".join(sorted(registry))
            raise ConfigError(
                f"Unknown DI adapter '{name}' in [tool.pytest_ast_impact.di].adapters. "
                f"Available: {available}"
            )
        if name not in seen:
            seen.add(name)
            active.append(registry[name])
    return active


def collect_di_edges(ctx: AnalysisContext, adapters: Sequence[DIAdapter]) -> list[DIEdge]:
    """Run all active DI adapters and return deduplicated `DIEdge`s in deterministic order."""
    seen: set[DIEdge] = set()
    edges: list[DIEdge] = []

    for adapter in adapters:
        adapter_name = getattr(adapter, "name", type(adapter).__name__)
        try:
            for edge in adapter.extract_edges(ctx):
                if not isinstance(edge, DIEdge):
                    raise TypeError(f"expected DIEdge, got {type(edge).__name__}")
                if edge not in seen:
                    seen.add(edge)
                    edges.append(edge)
        except Exception as exc:
            raise DIAdapterError(f"DI adapter '{adapter_name}' failed: {exc}") from exc

    return edges


__all__ = [
    "BUILTIN_ADAPTERS",
    "DIAdapterError",
    "ENTRY_POINT_GROUP",
    "collect_di_edges",
    "discover_adapters",
    "resolve_active_adapters",
]
