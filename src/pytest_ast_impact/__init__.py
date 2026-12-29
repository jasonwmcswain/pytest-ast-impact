"""Stateless, worktree-safe AST-based Regression Test Selection plugin for pytest."""

from __future__ import annotations

from pytest_ast_impact.config import ConfigError, ImpactPlan, PluginConfig, SelectionMode

__all__ = [
    "ConfigError",
    "ImpactPlan",
    "PluginConfig",
    "SelectionMode",
    "__version__",
]

__version__ = "0.1.0"
