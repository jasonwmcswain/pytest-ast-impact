"""Stateless, worktree-safe AST-based Regression Test Selection plugin for pytest."""

from __future__ import annotations

from pytest_ast_impact.barrel import (
    BarrelExports,
    extract_init_exports,
    has_init_side_effects,
    resolve_barrel_target,
)
from pytest_ast_impact.config import (
    ConfigError,
    DIConfig,
    DIReportSummary,
    ImpactPlan,
    PluginConfig,
    SelectionMode,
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
    "ConfigError",
    "DIAdapter",
    "DIConfig",
    "DIEdge",
    "DIReportSummary",
    "GeneratedBindings",
    "ImpactPlan",
    "ModuleInfo",
    "PluginConfig",
    "SelectionMode",
    "__version__",
    "extract_init_exports",
    "has_init_side_effects",
    "resolve_barrel_target",
]

__version__ = "0.3.0"
