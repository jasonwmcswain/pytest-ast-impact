"""Stateless, worktree-safe AST-based Regression Test Selection plugin for pytest."""

from __future__ import annotations

from pytest_ast_impact.barrel import (
    BarrelExports,
    extract_init_exports,
    has_init_side_effects,
    resolve_barrel_target,
)
from pytest_ast_impact.config import (
    BoundariesConfig,
    ConfigError,
    DIConfig,
    DIReportSummary,
    HubStat,
    ImpactPlan,
    PluginConfig,
    SelectionMode,
    SubtypePropagation,
    TraceStep,
)
from pytest_ast_impact.di.base import (
    AnalysisContext,
    DIAdapter,
    DIEdge,
    GeneratedBindings,
    ModuleInfo,
)

__all__ = [
    "AnalysisContext",
    "BarrelExports",
    "BoundariesConfig",
    "ConfigError",
    "DIAdapter",
    "DIConfig",
    "DIEdge",
    "DIReportSummary",
    "GeneratedBindings",
    "HubStat",
    "ImpactPlan",
    "ModuleInfo",
    "PluginConfig",
    "SelectionMode",
    "SubtypePropagation",
    "TraceStep",
    "__version__",
    "extract_init_exports",
    "has_init_side_effects",
    "resolve_barrel_target",
]

__version__ = "0.4.0"
