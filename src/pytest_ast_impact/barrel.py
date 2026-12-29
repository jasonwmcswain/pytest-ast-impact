"""Side-effect detection and symbol-level re-export resolution for package `__init__.py` files."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

_TYPE_ALIAS_TYPE: type[ast.AST] | None = getattr(ast, "TypeAlias", None)
_CYCLE_SENTINEL = object()


@dataclass(frozen=True)
class BarrelExports:
    """Export metadata for a single package `__init__.py`."""

    package_module: str
    has_side_effects: bool
    reexports: Mapping[str, str]
    local_defs: frozenset[str]
    has_star_import: bool


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _is_pure_target(target: ast.expr) -> bool:
    if isinstance(target, ast.Name):
        return True
    if isinstance(target, (ast.Tuple, ast.List)):
        return all(_is_pure_target(elt) for elt in target.elts)
    if isinstance(target, ast.Starred):
        return _is_pure_target(target.value)
    return False


def _is_pure_expr(expr: ast.expr) -> bool:
    if isinstance(expr, (ast.Constant, ast.Name)):
        return True
    if isinstance(expr, ast.Attribute):
        return _is_pure_expr(expr.value)
    if isinstance(expr, ast.Subscript):
        return _is_pure_expr(expr.value) and _is_pure_expr(expr.slice)
    if isinstance(expr, ast.Slice):
        return all(
            part is None or _is_pure_expr(part) for part in (expr.lower, expr.upper, expr.step)
        )
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_pure_expr(elt) for elt in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(
            (key is None or _is_pure_expr(key)) and _is_pure_expr(val)
            for key, val in zip(expr.keys, expr.values, strict=True)
        )
    if isinstance(expr, ast.BinOp):
        return _is_pure_expr(expr.left) and _is_pure_expr(expr.right)
    if isinstance(expr, ast.UnaryOp):
        return _is_pure_expr(expr.operand)
    if isinstance(expr, ast.BoolOp):
        return all(_is_pure_expr(val) for val in expr.values)
    if isinstance(expr, ast.JoinedStr):
        return all(_is_pure_expr(val) for val in expr.values)
    if isinstance(expr, ast.FormattedValue):
        return _is_pure_expr(expr.value) and (
            expr.format_spec is None or _is_pure_expr(expr.format_spec)
        )
    if isinstance(expr, ast.Starred):
        return _is_pure_expr(expr.value)
    return False


def _is_pure_stmt(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Expr):
        return isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)
    if isinstance(
        stmt,
        (
            ast.Import,
            ast.ImportFrom,
            ast.FunctionDef,
            ast.AsyncFunctionDef,
            ast.ClassDef,
            ast.Pass,
        ),
    ):
        return True
    if _TYPE_ALIAS_TYPE is not None and isinstance(stmt, _TYPE_ALIAS_TYPE):
        return True
    if isinstance(stmt, ast.Assign):
        return all(_is_pure_target(t) for t in stmt.targets) and _is_pure_expr(stmt.value)
    if isinstance(stmt, ast.AnnAssign):
        return isinstance(stmt.target, ast.Name) and (
            stmt.value is None or _is_pure_expr(stmt.value)
        )
    if isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
        return all(_is_pure_stmt(else_stmt) for else_stmt in stmt.orelse)
    return False


def has_init_side_effects(tree: ast.AST) -> bool:
    """Return `True` if an `__init__.py` AST executes side-effecting top-level code."""
    if not isinstance(tree, ast.Module):
        return True
    return any(not _is_pure_stmt(stmt) for stmt in tree.body)


def _extract_target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_extract_target_names(elt))
        return names
    if isinstance(target, ast.Starred):
        return _extract_target_names(target.value)
    return []


def _collect_init_statements(
    stmts: Sequence[ast.stmt],
    package_module: str,
    reexports: dict[str, str],
    local_defs: set[str],
) -> bool:
    has_star_import = False
    pkg_parts = package_module.split(".") if package_module else []

    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                if alias.asname:
                    reexports[alias.asname] = alias.name
                else:
                    top_level = alias.name.split(".", 1)[0]
                    reexports[top_level] = top_level
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level == 0:
                if not stmt.module:
                    continue
                for alias in stmt.names:
                    if alias.name == "*":
                        has_star_import = True
                        continue
                    exported = alias.asname or alias.name
                    reexports[exported] = f"{stmt.module}.{alias.name}"
            else:
                levels_up = stmt.level - 1
                if levels_up > len(pkg_parts):
                    continue
                base_parts = (
                    pkg_parts[: len(pkg_parts) - levels_up] if levels_up > 0 else list(pkg_parts)
                )
                resolved_base = (
                    ".".join([*base_parts, stmt.module]) if stmt.module else ".".join(base_parts)
                )
                for alias in stmt.names:
                    if alias.name == "*":
                        has_star_import = True
                        continue
                    exported = alias.asname or alias.name
                    target = f"{resolved_base}.{alias.name}" if resolved_base else alias.name
                    reexports[exported] = target
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            local_defs.add(stmt.name)
        elif _TYPE_ALIAS_TYPE is not None and isinstance(stmt, _TYPE_ALIAS_TYPE):
            name_node = getattr(stmt, "name", None)
            if isinstance(name_node, ast.Name):
                local_defs.add(name_node.id)
        elif isinstance(stmt, ast.Assign):
            if (
                len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Name)
                and stmt.value.id in reexports
            ):
                target_name = stmt.targets[0].id
                if target_name != "__all__":
                    reexports[target_name] = reexports[stmt.value.id]
            else:
                for target_node in stmt.targets:
                    for name in _extract_target_names(target_node):
                        if name != "__all__":
                            local_defs.add(name)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id != "__all__":
                if isinstance(stmt.value, ast.Name) and stmt.value.id in reexports:
                    reexports[stmt.target.id] = reexports[stmt.value.id]
                else:
                    local_defs.add(stmt.target.id)
        elif isinstance(stmt, ast.If):
            if _collect_init_statements(stmt.body, package_module, reexports, local_defs):
                has_star_import = True
            if _collect_init_statements(stmt.orelse, package_module, reexports, local_defs):
                has_star_import = True
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            if _collect_init_statements(stmt.body, package_module, reexports, local_defs):
                has_star_import = True
            for handler in stmt.handlers:
                if _collect_init_statements(handler.body, package_module, reexports, local_defs):
                    has_star_import = True
            if _collect_init_statements(stmt.orelse, package_module, reexports, local_defs):
                has_star_import = True
            if _collect_init_statements(stmt.finalbody, package_module, reexports, local_defs):
                has_star_import = True

    return has_star_import


def extract_init_exports(tree: ast.AST, package_module: str) -> BarrelExports:
    """Extract re-export mappings, local definitions, and side-effect status from `__init__.py`."""
    side_effects = has_init_side_effects(tree)
    reexports: dict[str, str] = {}
    local_defs: set[str] = set()
    has_star_import = False

    if isinstance(tree, ast.Module):
        has_star_import = _collect_init_statements(tree.body, package_module, reexports, local_defs)

    return BarrelExports(
        package_module=package_module,
        has_side_effects=side_effects,
        reexports=reexports,
        local_defs=frozenset(local_defs),
        has_star_import=has_star_import,
    )


def _longest_known_prefix(
    target: str,
    known_src_modules: frozenset[str],
) -> tuple[str | None, list[str]]:
    parts = target.split(".")
    for idx in range(len(parts), 0, -1):
        candidate = ".".join(parts[:idx])
        if candidate in known_src_modules:
            return candidate, parts[idx:]
    return None, parts


def _resolve_barrel_inner(
    package_module: str,
    symbol: str,
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    visited: set[tuple[str, str]],
) -> str | None | object:
    key = (package_module, symbol)
    if key in visited:
        return _CYCLE_SENTINEL
    visited.add(key)

    direct_submod = f"{package_module}.{symbol}" if package_module else symbol

    barrel = barrel_map.get(package_module)
    if barrel is not None:
        if symbol in barrel.local_defs:
            return None

        target = barrel.reexports.get(symbol)
        if target is not None:
            target_mod, trailing = _longest_known_prefix(target, known_src_modules)
            if target_mod is None:
                return None

            if target_mod in barrel_map and len(trailing) == 1:
                deeper = _resolve_barrel_inner(
                    target_mod,
                    trailing[0],
                    barrel_map,
                    known_src_modules,
                    visited,
                )
                if deeper is _CYCLE_SENTINEL:
                    return _CYCLE_SENTINEL
                if isinstance(deeper, str):
                    return deeper
                return target_mod

            return target_mod

    if direct_submod in known_src_modules:
        return direct_submod

    return None


def resolve_barrel_target(
    package_module: str,
    symbol: str,
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
) -> str | None:
    """Resolve `from <package_module> import <symbol>` through barrel re-export chains.

    Returns the concrete owning module name in `known_src_modules`, or `None` if `symbol`
    is defined locally in `package_module`, part of a re-export cycle, or cannot be statically
    resolved to a known source module.
    """
    result = _resolve_barrel_inner(
        package_module,
        symbol,
        barrel_map,
        known_src_modules,
        set(),
    )
    if isinstance(result, str):
        return result
    return None
