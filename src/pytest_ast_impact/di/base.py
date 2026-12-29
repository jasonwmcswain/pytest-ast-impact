"""Core data models, protocol, and AST symbol helpers for DI adapters."""

from __future__ import annotations

import ast
import builtins
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from pytest_ast_impact.barrel import BarrelExports, resolve_barrel_target

EdgeKind = Literal[
    "import",
    "subtype",
    "di_binding",
    "di_override",
    "pytest_plugin",
    "generated_binding",
]

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))


@dataclass(frozen=True)
class ModuleInfo:
    """Single-pass parsed representation of a Python module in the worktree."""

    path: Path
    module_name: str
    is_package: bool
    is_test: bool
    tree: ast.AST
    symbol_imports: Mapping[str, str]
    barrel_map: Mapping[str, BarrelExports] = field(default_factory=dict)


@dataclass(frozen=True)
class DIEdge:
    """Directed propagation edge: if `provider` changes, propagate impact to `consumer`."""

    provider: str
    consumer: str | Path
    kind: EdgeKind
    adapter: str
    detail: str = ""


@dataclass(frozen=True)
class AnalysisContext:
    """Read-only repository index passed to every `DIAdapter`."""

    worktree_root: Path
    src_roots: tuple[Path, ...]
    test_roots: tuple[Path, ...]
    modules: Mapping[str, ModuleInfo]
    modules_by_path: Mapping[Path, ModuleInfo]
    known_src_modules: frozenset[str]
    ignored_bases: frozenset[str]
    container_modules: tuple[str, ...] = ()


class DIAdapter(Protocol):
    """Protocol implemented by built-in and third-party DI adapters."""

    name: str

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        """Inspect `ctx.modules` and yield additional reverse-dependency edges."""
        ...


@dataclass(frozen=True)
class GeneratedBindings:
    """Layer 2 generated bindings loaded from `.ast-impact-bindings.toml`."""

    module_bindings: dict[str, tuple[str, ...]] = field(default_factory=dict)
    file_deps: dict[str, tuple[str, ...]] = field(default_factory=dict)


def unwrap_expr_name(node: ast.expr) -> str | None:
    """Unwrap subscript, attribute, and name expressions into a dotted string."""
    while isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = unwrap_expr_name(node.value)
        if parent is None:
            return None
        return f"{parent}.{node.attr}"
    return None


def resolve_dotted_to_module(dotted: str, known_src_modules: frozenset[str]) -> str | None:
    """Resolve a dotted symbol/module path to its owning module via longest-prefix match."""
    if not dotted:
        return None
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in known_src_modules:
            return candidate
    return None


def _defined_module_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    if not isinstance(tree, ast.Module):
        return names

    def _collect(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(stmt.name)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
            elif isinstance(stmt, ast.AnnAssign):
                if isinstance(stmt.target, ast.Name):
                    names.add(stmt.target.id)
            elif isinstance(stmt, ast.If):
                _collect(stmt.body)
                _collect(stmt.orelse)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                _collect(stmt.body)
                _collect(stmt.orelse)
                _collect(stmt.finalbody)
                for handler in stmt.handlers:
                    _collect(handler.body)

    _collect(tree.body)
    return names


def _resolve_with_barrels(
    resolved: str,
    mod: ModuleInfo,
    known_src_modules: frozenset[str],
) -> tuple[str, str | None]:
    owner = resolve_dotted_to_module(resolved, known_src_modules)
    if (
        owner is not None
        and mod.barrel_map
        and owner in mod.barrel_map
        and resolved.startswith(f"{owner}.")
    ):
        trailing = resolved[len(owner) + 1 :]
        sym = trailing.split(".", 1)[0]
        target_mod = resolve_barrel_target(owner, sym, mod.barrel_map, known_src_modules)
        if target_mod is not None and target_mod != owner:
            return (f"{target_mod}.{trailing}", target_mod)
    return (resolved, owner)


def resolve_symbol_to_module(
    expr: ast.expr,
    mod: ModuleInfo,
    known_src_modules: frozenset[str],
) -> tuple[str | None, str | None]:
    """Resolve an AST expression to `(resolved_dotted_symbol, owning_src_module)`."""
    raw = unwrap_expr_name(expr)
    if raw is None:
        return (None, None)

    parts = raw.split(".")
    for end in range(len(parts), 0, -1):
        prefix = ".".join(parts[:end])
        if prefix in mod.symbol_imports:
            imported_base = mod.symbol_imports[prefix]
            rest = ".".join(parts[end:])
            resolved = f"{imported_base}.{rest}" if rest else imported_base
            return _resolve_with_barrels(resolved, mod, known_src_modules)

    direct_resolved, direct_owner = _resolve_with_barrels(raw, mod, known_src_modules)
    if direct_owner is not None:
        return (direct_resolved, direct_owner)

    root = parts[0]
    local_names = _defined_module_names(mod.tree)
    if root in local_names and mod.module_name:
        resolved = f"{mod.module_name}.{raw}"
        return _resolve_with_barrels(resolved, mod, known_src_modules)

    if root in _BUILTIN_NAMES:
        return (f"builtins.{raw}", None)

    return (raw, None)
