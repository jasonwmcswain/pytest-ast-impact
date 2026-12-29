"""Stateless, worktree-safe AST-based Regression Test Selection plugin for pytest."""

from __future__ import annotations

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
]

__version__ = "0.1.0"
