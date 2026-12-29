"""Diff-hunk AST symbol mapping, intra-module symbol graphs, and subtype-only detection."""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from pytest_ast_impact.barrel import BarrelExports
from pytest_ast_impact.di.base import (
    ModuleInfo,
    resolve_dotted_to_module,
    resolve_symbol_to_module,
    unwrap_expr_name,
)

_TYPE_ALIAS_TYPE: type[ast.AST] | None = getattr(ast, "TypeAlias", None)


@dataclass(frozen=True)
class SymbolRef:
    """Reference from a module or top-level symbol to an imported module/symbol."""

    module: str
    symbol: str | None
    is_lazy: bool = False


@dataclass(frozen=True)
class ModuleSymbolGraph:
    """Intra-module symbol dependency graph for a single parsed Python module."""

    module_name: str
    defined_symbols: frozenset[str]
    top_level_refs: frozenset[SymbolRef]
    symbol_deps: Mapping[str, frozenset[SymbolRef]]
    inbound_symbol_map: Mapping[tuple[str, str | None], frozenset[str]]
    imported_from_module: Mapping[str, frozenset[str] | None]
    local_dependents: Mapping[str, frozenset[str]] = field(default_factory=dict)

    def expand_local_dirty_symbols(self, seeds: frozenset[str]) -> frozenset[str] | None:
        """Expand locally modified symbols to intra-module callers and top-level dependents.

        Returns `None` (whole-module dirty) if any transitive intra-module dependent is
        top-level module execution (`"*"`).
        """
        expanded: set[str] = set(seeds)
        stack: list[str] = list(seeds)
        while stack:
            sym = stack.pop()
            for dep in self.local_dependents.get(sym, ()):
                if dep == "*":
                    return None
                if dep not in expanded:
                    expanded.add(dep)
                    stack.append(dep)
        return frozenset(expanded)


def _stmt_start_lineno(stmt: ast.stmt) -> int:
    start = stmt.lineno
    if (
        isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and stmt.decorator_list
    ):
        start = min(start, *(dec.lineno for dec in stmt.decorator_list))
    return start


def _func_header_end_lineno(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    header_end = func.lineno
    for child in ast.walk(func.args):
        end_ln = getattr(child, "end_lineno", None)
        if isinstance(end_ln, int) and end_ln > header_end:
            header_end = end_ln
        ln = getattr(child, "lineno", None)
        if isinstance(ln, int) and ln > header_end:
            header_end = ln
    if func.returns is not None:
        ret_end = getattr(func.returns, "end_lineno", None) or getattr(func.returns, "lineno", None)
        if isinstance(ret_end, int) and ret_end > header_end:
            header_end = ret_end
    for tp in getattr(func, "type_params", ()):
        tp_end = getattr(tp, "end_lineno", None) or getattr(tp, "lineno", None)
        if isinstance(tp_end, int) and tp_end > header_end:
            header_end = tp_end
    return header_end


def _safe_func_body_span(func: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, int] | None:
    if not func.body or func.end_lineno is None:
        return None
    header_end = _func_header_end_lineno(func)
    first_body_start = _stmt_start_lineno(func.body[0])
    # Strictly exclude decorators and the `def ...:` header line(s), including single-line defs.
    if first_body_start <= header_end:
        return None
    if first_body_start > func.end_lineno:
        return None
    return (first_body_start, func.end_lineno)


def map_changed_lines_to_symbols(
    tree: ast.AST,
    changed_lines: frozenset[int] | None,
) -> frozenset[str] | None:
    """Map changed 1-indexed line numbers to owning top-level function/class names.

    Returns `None` (whole-module dirty) if `changed_lines` is `None`/empty, if `tree` is not
    an `ast.Module`, or if ANY changed line falls outside a safe function/method body span.
    """
    if changed_lines is None or not changed_lines or not isinstance(tree, ast.Module):
        return None

    safe_spans: list[tuple[int, int, str]] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            span = _safe_func_body_span(stmt)
            if span is not None:
                safe_spans.append((span[0], span[1], stmt.name))
        elif isinstance(stmt, ast.ClassDef):
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = _safe_func_body_span(member)
                    if span is not None:
                        safe_spans.append((span[0], span[1], stmt.name))

    if not safe_spans:
        return None

    dirty_symbols: set[str] = set()
    for line_no in changed_lines:
        owner: str | None = None
        for start, end, sym_name in safe_spans:
            if start <= line_no <= end:
                owner = sym_name
                break
        if owner is None:
            return None
        dirty_symbols.add(owner)

    return frozenset(dirty_symbols) if dirty_symbols else None


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _longest_known_prefix(
    dotted: str,
    known_src_modules: frozenset[str],
) -> tuple[str | None, list[str]]:
    if not dotted:
        return None, []
    parts = dotted.split(".")
    for idx in range(len(parts), 0, -1):
        candidate = ".".join(parts[:idx])
        if candidate in known_src_modules:
            return candidate, parts[idx:]
    return None, parts


def _resolve_barrel_symbol(
    package_module: str,
    symbol: str,
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    visited: set[tuple[str, str]],
) -> tuple[str, str | None]:
    key = (package_module, symbol)
    if key in visited:
        return (package_module, symbol)
    visited.add(key)

    barrel = barrel_map.get(package_module)
    if barrel is not None:
        if symbol in barrel.local_defs:
            return (package_module, symbol)
        target = barrel.reexports.get(symbol)
        if target is not None:
            target_mod, trailing = _longest_known_prefix(target, known_src_modules)
            if target_mod is not None:
                if not trailing:
                    return (target_mod, None)
                next_sym = trailing[0]
                if target_mod in barrel_map:
                    return _resolve_barrel_symbol(
                        target_mod,
                        next_sym,
                        barrel_map,
                        known_src_modules,
                        visited,
                    )
                return (target_mod, next_sym)

    direct_submod = f"{package_module}.{symbol}" if package_module else symbol
    if direct_submod in known_src_modules:
        return (direct_submod, None)

    return (package_module, symbol)


def _resolve_dotted_to_ref(
    dotted: str,
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    *,
    is_lazy: bool,
) -> SymbolRef | None:
    mod_name, trailing = _longest_known_prefix(dotted, known_src_modules)
    if mod_name is None:
        return None
    if not trailing:
        return SymbolRef(module=mod_name, symbol=None, is_lazy=is_lazy)
    sym = trailing[0]
    if mod_name in barrel_map:
        resolved_mod, resolved_sym = _resolve_barrel_symbol(
            mod_name,
            sym,
            barrel_map,
            known_src_modules,
            set(),
        )
        if resolved_sym is None and len(trailing) > 1:
            resolved_sym = trailing[1]
        return SymbolRef(module=resolved_mod, symbol=resolved_sym, is_lazy=is_lazy)
    return SymbolRef(module=mod_name, symbol=sym, is_lazy=is_lazy)


def _resolve_import_from_base(
    node: ast.ImportFrom,
    current_module: str,
    is_package: bool,
) -> str | None:
    if node.level == 0:
        return node.module or None
    mod_parts = current_module.split(".") if current_module else []
    pkg_parts = mod_parts if is_package else mod_parts[:-1]
    levels_up = node.level - 1
    if levels_up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - levels_up] if levels_up > 0 else list(pkg_parts)
    if node.module:
        return ".".join([*base_parts, node.module])
    return ".".join(base_parts) or None


def _record_imported_symbol(
    imported_from_module: dict[str, set[str] | None],
    module: str,
    symbol: str | None,
) -> None:
    if symbol is None:
        imported_from_module[module] = None
        return
    existing = imported_from_module.get(module)
    if module in imported_from_module and existing is None:
        return
    if existing is None:
        imported_from_module[module] = {symbol}
    else:
        existing.add(symbol)


def _extract_attr_chain(node: ast.AST) -> tuple[str | None, ast.AST | None]:
    """Return `(dotted_chain, None)` for pure Name/Attribute chains, or `(None, base_expr)`."""
    if isinstance(node, ast.Name):
        return (node.id, None)
    if isinstance(node, ast.Attribute):
        parent_chain, non_chain_base = _extract_attr_chain(node.value)
        if parent_chain is not None:
            return (f"{parent_chain}.{node.attr}", None)
        return (None, non_chain_base if non_chain_base is not None else node.value)
    return (None, node)


def _resolve_chain_against_scopes(
    chain: str,
    local_lazy_bindings: Mapping[str, str],
    top_level_bindings: Mapping[str, str],
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    defined_symbols: frozenset[str],
) -> tuple[SymbolRef | None, str | None]:
    parts = chain.split(".")

    for end in range(len(parts), 0, -1):
        prefix = ".".join(parts[:end])
        if prefix in local_lazy_bindings:
            base = local_lazy_bindings[prefix]
            rest = ".".join(parts[end:])
            dotted = f"{base}.{rest}" if rest else base
            ref = _resolve_dotted_to_ref(dotted, barrel_map, known_src_modules, is_lazy=True)
            return (ref, None)

    for end in range(len(parts), 0, -1):
        prefix = ".".join(parts[:end])
        if prefix in top_level_bindings:
            base = top_level_bindings[prefix]
            rest = ".".join(parts[end:])
            dotted = f"{base}.{rest}" if rest else base
            ref = _resolve_dotted_to_ref(dotted, barrel_map, known_src_modules, is_lazy=False)
            return (ref, None)

    root = parts[0]
    if root in defined_symbols:
        return (None, root)

    direct_ref = _resolve_dotted_to_ref(chain, barrel_map, known_src_modules, is_lazy=False)
    return (direct_ref, None)


def _collect_lazy_import_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()

    def _walk_def(node: ast.AST) -> None:
        for child in ast.walk(node):
            if isinstance(child, ast.Import):
                for alias in child.names:
                    if alias.name == "*":
                        continue
                    names.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(child, ast.ImportFrom):
                for alias in child.names:
                    if alias.name == "*":
                        continue
                    names.add(alias.asname or alias.name)

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _walk_def(stmt)
        elif isinstance(stmt, ast.ClassDef):
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _walk_def(member)

    return names


def _collect_defined_symbols(stmts: Sequence[ast.stmt], out: set[str]) -> None:
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(stmt.name)
        elif _TYPE_ALIAS_TYPE is not None and isinstance(stmt, _TYPE_ALIAS_TYPE):
            name_node = getattr(stmt, "name", None)
            if isinstance(name_node, ast.Name):
                out.add(name_node.id)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    out.add(target.id)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name):
                out.add(stmt.target.id)
        elif isinstance(stmt, ast.If):
            _collect_defined_symbols(stmt.body, out)
            _collect_defined_symbols(stmt.orelse, out)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            _collect_defined_symbols(stmt.body, out)
            _collect_defined_symbols(stmt.orelse, out)
            _collect_defined_symbols(stmt.finalbody, out)
            for handler in stmt.handlers:
                _collect_defined_symbols(handler.body, out)


def _process_import_stmt(
    stmt: ast.Import | ast.ImportFrom,
    *,
    current_module: str,
    is_package: bool,
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    is_lazy: bool,
    bindings: dict[str, str],
    imported_from_module: dict[str, set[str] | None],
    refs_out: set[SymbolRef] | None = None,
    reexport_inbound: dict[tuple[str, str | None], set[str]] | None = None,
) -> None:
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            if alias.name == "*":
                continue
            if alias.asname:
                bindings[alias.asname] = alias.name
                local_name = alias.asname
            else:
                local_name = alias.name.split(".", 1)[0]
                bindings[local_name] = local_name
            owner, trailing = _longest_known_prefix(alias.name, known_src_modules)
            if owner is not None and not trailing:
                _record_imported_symbol(imported_from_module, owner, None)
                if refs_out is not None:
                    refs_out.add(SymbolRef(module=owner, symbol=None, is_lazy=is_lazy))
                if reexport_inbound is not None and (alias.asname or alias.name == owner):
                    reexport_inbound[(owner, None)].add(local_name)
    else:
        resolved_base = _resolve_import_from_base(stmt, current_module, is_package)
        if not resolved_base:
            return
        for alias in stmt.names:
            if alias.name == "*":
                owner, trailing = _longest_known_prefix(resolved_base, known_src_modules)
                if owner is not None and not trailing:
                    _record_imported_symbol(imported_from_module, owner, None)
                    if refs_out is not None:
                        refs_out.add(SymbolRef(module=owner, symbol=None, is_lazy=is_lazy))
                continue
            local_name = alias.asname or alias.name
            dotted = f"{resolved_base}.{alias.name}"
            bindings[local_name] = dotted
            ref = _resolve_dotted_to_ref(
                dotted,
                barrel_map,
                known_src_modules,
                is_lazy=is_lazy,
            )
            if ref is not None:
                _record_imported_symbol(imported_from_module, ref.module, ref.symbol)
                if refs_out is not None:
                    refs_out.add(ref)
                if reexport_inbound is not None:
                    reexport_inbound[(ref.module, ref.symbol)].add(local_name)


def _walk_refs(
    node: ast.AST,
    *,
    current_module: str,
    is_package: bool,
    top_level_bindings: Mapping[str, str],
    local_lazy_bindings: dict[str, str],
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    defined_symbols: frozenset[str],
    imported_from_module: dict[str, set[str] | None],
    refs_out: set[SymbolRef],
    siblings_out: set[str],
    ignore_lazy_imports: bool,
    inside_def: bool,
) -> None:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        if inside_def and not ignore_lazy_imports:
            _process_import_stmt(
                node,
                current_module=current_module,
                is_package=is_package,
                barrel_map=barrel_map,
                known_src_modules=known_src_modules,
                is_lazy=True,
                bindings=local_lazy_bindings,
                imported_from_module=imported_from_module,
                refs_out=refs_out,
            )
        return

    if isinstance(node, (ast.Attribute, ast.Name)):
        chain, non_chain_base = _extract_attr_chain(node)
        if chain is not None:
            ref, sibling = _resolve_chain_against_scopes(
                chain,
                local_lazy_bindings,
                top_level_bindings,
                barrel_map,
                known_src_modules,
                defined_symbols,
            )
            if ref is not None:
                refs_out.add(ref)
            if sibling is not None:
                siblings_out.add(sibling)
            return
        if non_chain_base is not None:
            _walk_refs(
                non_chain_base,
                current_module=current_module,
                is_package=is_package,
                top_level_bindings=top_level_bindings,
                local_lazy_bindings=local_lazy_bindings,
                barrel_map=barrel_map,
                known_src_modules=known_src_modules,
                defined_symbols=defined_symbols,
                imported_from_module=imported_from_module,
                refs_out=refs_out,
                siblings_out=siblings_out,
                ignore_lazy_imports=ignore_lazy_imports,
                inside_def=inside_def,
            )
        return

    next_inside_def = inside_def or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    for child in ast.iter_child_nodes(node):
        _walk_refs(
            child,
            current_module=current_module,
            is_package=is_package,
            top_level_bindings=top_level_bindings,
            local_lazy_bindings=local_lazy_bindings,
            barrel_map=barrel_map,
            known_src_modules=known_src_modules,
            defined_symbols=defined_symbols,
            imported_from_module=imported_from_module,
            refs_out=refs_out,
            siblings_out=siblings_out,
            ignore_lazy_imports=ignore_lazy_imports,
            inside_def=next_inside_def,
        )


def build_module_symbol_graph(
    tree: ast.AST,
    current_module: str,
    is_package: bool,
    symbol_imports: Mapping[str, str],
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    *,
    ignore_lazy_imports: bool = False,
) -> ModuleSymbolGraph:
    """Build an intra-module symbol dependency graph from an already-parsed AST."""
    if not isinstance(tree, ast.Module):
        return ModuleSymbolGraph(
            module_name=current_module,
            defined_symbols=frozenset(),
            top_level_refs=frozenset(),
            symbol_deps={},
            inbound_symbol_map={},
            imported_from_module={},
        )

    defined_set: set[str] = set()
    _collect_defined_symbols(tree.body, defined_set)
    defined_symbols = frozenset(defined_set)

    top_level_bindings: dict[str, str] = {}
    imported_from_module_mut: dict[str, set[str] | None] = {}
    reexport_inbound: dict[tuple[str, str | None], set[str]] = defaultdict(set)
    top_level_refs_mut: set[SymbolRef] = set()
    top_level_siblings: set[str] = set()

    def _collect_top_level_imports(stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                star_refs: set[SymbolRef] = set()
                _process_import_stmt(
                    stmt,
                    current_module=current_module,
                    is_package=is_package,
                    barrel_map=barrel_map,
                    known_src_modules=known_src_modules,
                    is_lazy=False,
                    bindings=top_level_bindings,
                    imported_from_module=imported_from_module_mut,
                    refs_out=star_refs,
                    reexport_inbound=reexport_inbound,
                )
                # Only star imports execute/rebind all symbols at import time into top_level_refs.
                if isinstance(stmt, ast.ImportFrom) and any(a.name == "*" for a in stmt.names):
                    top_level_refs_mut.update(star_refs)
            elif isinstance(stmt, ast.If):
                _collect_top_level_imports(stmt.body)
                _collect_top_level_imports(stmt.orelse)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                _collect_top_level_imports(stmt.body)
                _collect_top_level_imports(stmt.orelse)
                _collect_top_level_imports(stmt.finalbody)
                for handler in stmt.handlers:
                    _collect_top_level_imports(handler.body)

    _collect_top_level_imports(tree.body)

    lazy_only_names = _collect_lazy_import_names(tree) - set(top_level_bindings)
    for local_name, dotted in symbol_imports.items():
        if local_name not in top_level_bindings and local_name not in lazy_only_names:
            top_level_bindings[local_name] = dotted

    direct_symbol_refs: dict[str, set[SymbolRef]] = {}
    symbol_siblings: dict[str, set[str]] = defaultdict(set)

    def _walk_top_level_stmts(stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                continue
            if (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                refs = direct_symbol_refs.setdefault(stmt.name, set())
                sibs = symbol_siblings[stmt.name]
                local_lazy: dict[str, str] = {}
                # Function decorators and default argument expressions execute at import time.
                func_import_time_nodes: list[ast.AST] = [
                    *stmt.decorator_list,
                    *stmt.args.defaults,
                    *(d for d in stmt.args.kw_defaults if d is not None),
                ]
                for hdr_node in func_import_time_nodes:
                    hdr_refs: set[SymbolRef] = set()
                    hdr_sibs: set[str] = set()
                    _walk_refs(
                        hdr_node,
                        current_module=current_module,
                        is_package=is_package,
                        top_level_bindings=top_level_bindings,
                        local_lazy_bindings={},
                        barrel_map=barrel_map,
                        known_src_modules=known_src_modules,
                        defined_symbols=defined_symbols,
                        imported_from_module=imported_from_module_mut,
                        refs_out=hdr_refs,
                        siblings_out=hdr_sibs,
                        ignore_lazy_imports=ignore_lazy_imports,
                        inside_def=False,
                    )
                    top_level_refs_mut.update(hdr_refs)
                    top_level_siblings.update(hdr_sibs)
                    refs.update(hdr_refs)
                    sibs.update(hdr_sibs)
                _walk_refs(
                    stmt.args,
                    current_module=current_module,
                    is_package=is_package,
                    top_level_bindings=top_level_bindings,
                    local_lazy_bindings=local_lazy,
                    barrel_map=barrel_map,
                    known_src_modules=known_src_modules,
                    defined_symbols=defined_symbols,
                    imported_from_module=imported_from_module_mut,
                    refs_out=refs,
                    siblings_out=sibs,
                    ignore_lazy_imports=ignore_lazy_imports,
                    inside_def=True,
                )
                if stmt.returns is not None:
                    _walk_refs(
                        stmt.returns,
                        current_module=current_module,
                        is_package=is_package,
                        top_level_bindings=top_level_bindings,
                        local_lazy_bindings=local_lazy,
                        barrel_map=barrel_map,
                        known_src_modules=known_src_modules,
                        defined_symbols=defined_symbols,
                        imported_from_module=imported_from_module_mut,
                        refs_out=refs,
                        siblings_out=sibs,
                        ignore_lazy_imports=ignore_lazy_imports,
                        inside_def=True,
                    )
                for body_stmt in stmt.body:
                    _walk_refs(
                        body_stmt,
                        current_module=current_module,
                        is_package=is_package,
                        top_level_bindings=top_level_bindings,
                        local_lazy_bindings=local_lazy,
                        barrel_map=barrel_map,
                        known_src_modules=known_src_modules,
                        defined_symbols=defined_symbols,
                        imported_from_module=imported_from_module_mut,
                        refs_out=refs,
                        siblings_out=sibs,
                        ignore_lazy_imports=ignore_lazy_imports,
                        inside_def=True,
                    )
                sibs.discard(stmt.name)
            elif isinstance(stmt, ast.ClassDef):
                refs = direct_symbol_refs.setdefault(stmt.name, set())
                sibs = symbol_siblings[stmt.name]
                local_lazy = {}
                # Class bases, keywords, and decorators execute at import time.
                for hdr_node in (*stmt.decorator_list, *stmt.bases, *stmt.keywords):
                    hdr_refs = set()
                    hdr_sibs = set()
                    _walk_refs(
                        hdr_node,
                        current_module=current_module,
                        is_package=is_package,
                        top_level_bindings=top_level_bindings,
                        local_lazy_bindings={},
                        barrel_map=barrel_map,
                        known_src_modules=known_src_modules,
                        defined_symbols=defined_symbols,
                        imported_from_module=imported_from_module_mut,
                        refs_out=hdr_refs,
                        siblings_out=hdr_sibs,
                        ignore_lazy_imports=ignore_lazy_imports,
                        inside_def=False,
                    )
                    top_level_refs_mut.update(hdr_refs)
                    top_level_siblings.update(hdr_sibs)
                    refs.update(hdr_refs)
                    sibs.update(hdr_sibs)
                for member in stmt.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        # Method decorators and default arguments execute at class-definition
                        # (import) time.
                        method_import_nodes: list[ast.AST] = [
                            *member.decorator_list,
                            *member.args.defaults,
                            *(d for d in member.args.kw_defaults if d is not None),
                        ]
                        for m_hdr in method_import_nodes:
                            m_refs: set[SymbolRef] = set()
                            m_sibs: set[str] = set()
                            _walk_refs(
                                m_hdr,
                                current_module=current_module,
                                is_package=is_package,
                                top_level_bindings=top_level_bindings,
                                local_lazy_bindings={},
                                barrel_map=barrel_map,
                                known_src_modules=known_src_modules,
                                defined_symbols=defined_symbols,
                                imported_from_module=imported_from_module_mut,
                                refs_out=m_refs,
                                siblings_out=m_sibs,
                                ignore_lazy_imports=ignore_lazy_imports,
                                inside_def=False,
                            )
                            top_level_refs_mut.update(m_refs)
                            top_level_siblings.update(m_sibs)
                            refs.update(m_refs)
                            sibs.update(m_sibs)
                        _walk_refs(
                            member,
                            current_module=current_module,
                            is_package=is_package,
                            top_level_bindings=top_level_bindings,
                            local_lazy_bindings=local_lazy,
                            barrel_map=barrel_map,
                            known_src_modules=known_src_modules,
                            defined_symbols=defined_symbols,
                            imported_from_module=imported_from_module_mut,
                            refs_out=refs,
                            siblings_out=sibs,
                            ignore_lazy_imports=ignore_lazy_imports,
                            inside_def=True,
                        )
                    else:
                        # Skip bare string docstrings; all other class-body statements execute
                        # at import time when the class is defined.
                        if (
                            isinstance(member, ast.Expr)
                            and isinstance(member.value, ast.Constant)
                            and isinstance(member.value.value, str)
                        ):
                            continue
                        cb_refs: set[SymbolRef] = set()
                        cb_sibs: set[str] = set()
                        _walk_refs(
                            member,
                            current_module=current_module,
                            is_package=is_package,
                            top_level_bindings=top_level_bindings,
                            local_lazy_bindings=local_lazy,
                            barrel_map=barrel_map,
                            known_src_modules=known_src_modules,
                            defined_symbols=defined_symbols,
                            imported_from_module=imported_from_module_mut,
                            refs_out=cb_refs,
                            siblings_out=cb_sibs,
                            ignore_lazy_imports=ignore_lazy_imports,
                            inside_def=False,
                        )
                        top_level_refs_mut.update(cb_refs)
                        top_level_siblings.update(cb_sibs)
                        refs.update(cb_refs)
                        sibs.update(cb_sibs)
                sibs.discard(stmt.name)
            elif isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
                _walk_top_level_stmts(stmt.orelse)
            else:
                _walk_refs(
                    stmt,
                    current_module=current_module,
                    is_package=is_package,
                    top_level_bindings=top_level_bindings,
                    local_lazy_bindings={},
                    barrel_map=barrel_map,
                    known_src_modules=known_src_modules,
                    defined_symbols=defined_symbols,
                    imported_from_module=imported_from_module_mut,
                    refs_out=top_level_refs_mut,
                    siblings_out=top_level_siblings,
                    ignore_lazy_imports=ignore_lazy_imports,
                    inside_def=False,
                )

    _walk_top_level_stmts(tree.body)

    local_dependents_mut: dict[str, set[str]] = defaultdict(set)
    for sym_name, sibs in symbol_siblings.items():
        for sib in sibs:
            local_dependents_mut[sib].add(sym_name)
    for sib in top_level_siblings:
        local_dependents_mut[sib].add("*")

    # Fixed-point closure over sibling references within the module.
    changed = True
    while changed:
        changed = False
        for sym_name, sibs in symbol_siblings.items():
            sym_refs = direct_symbol_refs.setdefault(sym_name, set())
            before = len(sym_refs)
            for sib in sibs:
                if sib in direct_symbol_refs:
                    sym_refs.update(direct_symbol_refs[sib])
            if len(sym_refs) > before:
                changed = True

        top_before = len(top_level_refs_mut)
        for sib in top_level_siblings:
            if sib in direct_symbol_refs:
                top_level_refs_mut.update(direct_symbol_refs[sib])
        if len(top_level_refs_mut) > top_before:
            changed = True

    inbound_mut: dict[tuple[str, str | None], set[str]] = defaultdict(set)
    for key, aliases in reexport_inbound.items():
        inbound_mut[key].update(aliases)

    for ref in top_level_refs_mut:
        inbound_mut[(ref.module, ref.symbol)].add("*")

    for sym_name, refs in direct_symbol_refs.items():
        for ref in refs:
            inbound_mut[(ref.module, ref.symbol)].add(sym_name)

    return ModuleSymbolGraph(
        module_name=current_module,
        defined_symbols=defined_symbols,
        top_level_refs=frozenset(top_level_refs_mut),
        symbol_deps={k: frozenset(v) for k, v in direct_symbol_refs.items()},
        inbound_symbol_map={k: frozenset(v) for k, v in inbound_mut.items()},
        imported_from_module={
            mod: (None if syms is None else frozenset(syms))
            for mod, syms in imported_from_module_mut.items()
        },
        local_dependents={k: frozenset(v) for k, v in local_dependents_mut.items()},
    )


def _alias_resolves_to_module(
    dotted_target: str,
    target_module: str,
    mod: ModuleInfo,
    known_src_modules: frozenset[str],
) -> bool:
    owner = resolve_dotted_to_module(dotted_target, known_src_modules)
    if owner == target_module:
        return True
    if owner is not None and mod.barrel_map and owner in mod.barrel_map:
        ref = _resolve_dotted_to_ref(
            dotted_target,
            mod.barrel_map,
            known_src_modules,
            is_lazy=False,
        )
        if ref is not None and ref.module == target_module:
            return True
    return False


def _expr_references_module(
    expr: ast.expr,
    protocol_module: str,
    mod: ModuleInfo,
    known_src_modules: frozenset[str],
    protocol_aliases: frozenset[str],
) -> bool:
    _, owner = resolve_symbol_to_module(expr, mod, known_src_modules)
    if owner == protocol_module:
        return True
    raw = unwrap_expr_name(expr)
    if raw is not None:
        root = raw.split(".", 1)[0]
        if root in protocol_aliases:
            return True
    return False


def is_subtype_only_consumer(
    tree: ast.AST,
    protocol_module: str,
    mod: ModuleInfo,
    known_src_modules: frozenset[str],
) -> bool:
    """Return `True` iff `mod` references `protocol_module` ONLY in `ClassDef.bases`.

    Always returns `False` for test modules (`mod.is_test`) so conformance tests are never pruned.
    """
    if mod.is_test or not isinstance(tree, ast.Module):
        return False

    protocol_aliases = frozenset(
        alias
        for alias, target in mod.symbol_imports.items()
        if _alias_resolves_to_module(target, protocol_module, mod, known_src_modules)
    )

    has_base_ref = False
    has_non_base_ref = False

    def _walk(node: ast.AST) -> None:
        nonlocal has_base_ref, has_non_base_ref
        if has_non_base_ref:
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if _expr_references_module(
                    base,
                    protocol_module,
                    mod,
                    known_src_modules,
                    protocol_aliases,
                ):
                    has_base_ref = True
            for dec in node.decorator_list:
                _walk(dec)
            for kw in node.keywords:
                _walk(kw)
            for tp in getattr(node, "type_params", ()):
                _walk(tp)
            for body_stmt in node.body:
                _walk(body_stmt)
            return
        if isinstance(node, (ast.Attribute, ast.Name)):
            chain, non_chain_base = _extract_attr_chain(node)
            if chain is not None:
                if _expr_references_module(
                    node,
                    protocol_module,
                    mod,
                    known_src_modules,
                    protocol_aliases,
                ):
                    has_non_base_ref = True
                return
            if non_chain_base is not None:
                _walk(non_chain_base)
            return

        for child in ast.iter_child_nodes(node):
            _walk(child)

    _walk(tree)
    return has_base_ref and not has_non_base_ref
