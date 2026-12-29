"""Static Python AST import extraction and reverse-dependency graph traversal."""

from __future__ import annotations

import ast
import logging
from collections import defaultdict, deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pytest_ast_impact.barrel import (
    BarrelExports,
    extract_init_exports,
    resolve_barrel_target,
)
from pytest_ast_impact.config import (
    DEFAULT_TEST_FILE_GLOBS,
    BoundariesConfig,
    DIConfig,
    DIReportSummary,
    HubStat,
    TraceStep,
    is_test_file,
    iter_python_files,
    match_glob,
)
from pytest_ast_impact.di import collect_di_edges, resolve_active_adapters
from pytest_ast_impact.di.base import AnalysisContext, DIEdge, GeneratedBindings, ModuleInfo
from pytest_ast_impact.symbols import (
    ModuleSymbolGraph,
    build_module_symbol_graph,
    is_subtype_only_consumer,
    map_changed_lines_to_symbols,
)

logger = logging.getLogger(__name__)

_EDGE_KIND_PRIORITY: Mapping[str, int] = {
    "import": 0,
    "barrel_reexport": 1,
    "lazy_import": 2,
}

_DI_EDGE_KINDS: frozenset[str] = frozenset(
    {
        "subtype",
        "di_binding",
        "di_override",
        "pytest_plugin",
        "generated_binding",
    }
)


@dataclass(frozen=True)
class GraphAnalysisResult:
    """Detailed output of reverse-dependency and DI impact graph traversal."""

    affected_tests: frozenset[Path]
    di_summary: DIReportSummary | None
    traces: Mapping[str, tuple[TraceStep, ...]]
    top_hubs: tuple[HubStat, ...]


def path_to_module(path: Path, root: Path) -> str:
    """Convert `<root>/pkg/core/auth.py` to `'pkg.core.auth'` (stripping `.__init__`)."""
    rel = path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _relative_posix(path: Path, worktree_root: Path) -> str:
    try:
        return path.relative_to(worktree_root).as_posix()
    except ValueError:
        return path.as_posix()


def _add_module_and_prefixes(target: set[str], module_name: str) -> None:
    if not module_name:
        return
    parts = module_name.split(".")
    for idx in range(1, len(parts) + 1):
        prefix = ".".join(parts[:idx])
        if prefix:
            target.add(prefix)


def _parse_file(file_path: Path) -> ast.AST | None:
    try:
        source = file_path.read_bytes()
        return ast.parse(source, filename=str(file_path))
    except (SyntaxError, UnicodeDecodeError, ValueError, OSError) as exc:
        logger.warning("pytest-ast-impact: skipping unparseable file %s: %s", file_path, exc)
        return None


def _extract_imports_from_tree(
    tree: ast.AST,
    current_module: str | None = None,
    is_package: bool = False,
) -> set[str]:
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_module_and_prefixes(imports, alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if not node.module:
                    continue
                _add_module_and_prefixes(imports, node.module)
                for alias in node.names:
                    if alias.name != "*":
                        imports.add(f"{node.module}.{alias.name}")
            else:
                if current_module is None:
                    continue
                mod_parts = current_module.split(".") if current_module else []
                pkg_parts = mod_parts if is_package else mod_parts[:-1]
                levels_up = node.level - 1
                if levels_up > len(pkg_parts):
                    continue
                base_parts = (
                    pkg_parts[: len(pkg_parts) - levels_up] if levels_up > 0 else list(pkg_parts)
                )
                if node.module:
                    resolved = ".".join([*base_parts, node.module])
                    _add_module_and_prefixes(imports, resolved)
                    for alias in node.names:
                        if alias.name != "*":
                            imports.add(f"{resolved}.{alias.name}")
                else:
                    base_mod = ".".join(base_parts)
                    if base_mod:
                        _add_module_and_prefixes(imports, base_mod)
                    for alias in node.names:
                        if alias.name != "*":
                            target_mod = f"{base_mod}.{alias.name}" if base_mod else alias.name
                            _add_module_and_prefixes(imports, target_mod)
    return imports


def _matches_any_glob(path: Path, worktree_root: Path, globs: Sequence[str]) -> bool:
    if not globs:
        return False
    rel_posix = _relative_posix(path, worktree_root)
    return any(match_glob(rel_posix, pattern) for pattern in globs)


def _iter_import_nodes(
    tree: ast.AST,
    *,
    ignore_lazy_imports: bool = False,
) -> Iterator[tuple[ast.Import | ast.ImportFrom, bool]]:
    def _walk(
        node: ast.AST,
        inside_def: bool,
    ) -> Iterator[tuple[ast.Import | ast.ImportFrom, bool]]:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if not (inside_def and ignore_lazy_imports):
                yield (node, inside_def)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if ignore_lazy_imports:
                return
            for child in ast.iter_child_nodes(node):
                yield from _walk(child, True)
            return
        for child in ast.iter_child_nodes(node):
            yield from _walk(child, inside_def)

    yield from _walk(tree, False)


def _record_direct_kind(direct: dict[str, str], target: str, kind: str) -> None:
    if not target:
        return
    existing = direct.get(target)
    if existing is None or _EDGE_KIND_PRIORITY.get(kind, 99) < _EDGE_KIND_PRIORITY.get(
        existing, 99
    ):
        direct[target] = kind


def extract_symbol_imports(
    tree: ast.AST,
    current_module: str | None = None,
    is_package: bool = False,
    *,
    ignore_lazy_imports: bool = False,
) -> dict[str, str]:
    """Build a local-alias to resolved dotted-symbol map from an AST."""
    symbols: dict[str, str] = {}
    for node, _ in _iter_import_nodes(tree, ignore_lazy_imports=ignore_lazy_imports):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "*":
                    continue
                if alias.asname:
                    symbols[alias.asname] = alias.name
                else:
                    top_level = alias.name.split(".", 1)[0]
                    symbols[top_level] = top_level
        else:
            if node.level == 0:
                if not node.module:
                    continue
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local_name = alias.asname or alias.name
                    symbols[local_name] = f"{node.module}.{alias.name}"
            else:
                if current_module is None:
                    continue
                mod_parts = current_module.split(".") if current_module else []
                pkg_parts = mod_parts if is_package else mod_parts[:-1]
                levels_up = node.level - 1
                if levels_up > len(pkg_parts):
                    continue
                base_parts = (
                    pkg_parts[: len(pkg_parts) - levels_up] if levels_up > 0 else list(pkg_parts)
                )
                resolved_base = (
                    ".".join([*base_parts, node.module]) if node.module else ".".join(base_parts)
                )
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local_name = alias.asname or alias.name
                    target = f"{resolved_base}.{alias.name}" if resolved_base else alias.name
                    symbols[local_name] = target
    return symbols


def extract_imports(
    file_path: Path,
    current_module: str | None = None,
    is_package: bool = False,
) -> set[str]:
    """Parse a Python file and return imported module names (including parent prefixes)."""
    tree = _parse_file(file_path)
    if tree is None:
        return set()
    return _extract_imports_from_tree(
        tree,
        current_module=current_module,
        is_package=is_package,
    )


def _find_most_specific_root(path: Path, roots: Sequence[Path]) -> Path | None:
    best: Path | None = None
    best_depth = -1
    for root in roots:
        if path.is_relative_to(root):
            depth = len(root.parts)
            if depth > best_depth:
                best = root
                best_depth = depth
    return best


def _test_module_names(
    path: Path,
    worktree_root: Path,
    test_root: Path,
) -> list[str]:
    names: list[str] = []
    if path.is_relative_to(worktree_root):
        mod_from_worktree = path_to_module(path, worktree_root)
        if mod_from_worktree:
            names.append(mod_from_worktree)
    mod_from_test_root = path_to_module(path, test_root)
    if mod_from_test_root and mod_from_test_root not in names:
        names.append(mod_from_test_root)
    return names


def _classify_path(
    path: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
) -> tuple[Path | None, Path | None, bool]:
    """Return `(src_root, test_root, is_test_primary)` using deepest-root precedence."""
    src_root = _find_most_specific_root(path, src_roots)
    test_root = _find_most_specific_root(path, test_roots)
    if test_root is None:
        return src_root, None, False
    if src_root is None:
        return None, test_root, True
    if len(src_root.parts) > len(test_root.parts):
        return src_root, test_root, False
    return src_root, test_root, True


def _proper_ancestors(module_name: str) -> list[str]:
    if not module_name or "." not in module_name:
        return []
    parts = module_name.split(".")
    return [".".join(parts[:idx]) for idx in range(1, len(parts))]


def _should_subscribe_ancestor(
    ancestor: str,
    barrel_map: Mapping[str, BarrelExports],
    strict_init_ancestors: bool,
) -> bool:
    if strict_init_ancestors:
        return True
    barrel = barrel_map.get(ancestor)
    return barrel is not None and barrel.has_side_effects


def _record_ancestors(
    module_name: str,
    direct: dict[str, str],
    ancestors: set[str],
    barrel_map: Mapping[str, BarrelExports],
    strict_init_ancestors: bool,
    edge_kind: str,
) -> None:
    for anc in _proper_ancestors(module_name):
        ancestors.add(anc)
        if _should_subscribe_ancestor(anc, barrel_map, strict_init_ancestors):
            _record_direct_kind(direct, anc, edge_kind)


def _extract_import_edges_from_tree(
    tree: ast.AST,
    *,
    current_module: str | None = None,
    is_package: bool = False,
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    strict_init_ancestors: bool = False,
    ignore_lazy_imports: bool = False,
) -> tuple[dict[str, str], set[str]]:
    """Extract `(direct_target_kinds, ancestor_targets)` from an AST with barrel resolution."""
    direct: dict[str, str] = {}
    ancestors: set[str] = set()

    for node, is_lazy in _iter_import_nodes(tree, ignore_lazy_imports=ignore_lazy_imports):
        base_kind = "lazy_import" if is_lazy else "import"
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name
                if not mod:
                    continue
                _record_direct_kind(direct, mod, base_kind)
                _record_ancestors(
                    mod, direct, ancestors, barrel_map, strict_init_ancestors, base_kind
                )
        else:
            if node.level == 0:
                if not node.module:
                    continue
                resolved_pkg = node.module
            else:
                if current_module is None:
                    continue
                mod_parts = current_module.split(".") if current_module else []
                pkg_parts = mod_parts if is_package else mod_parts[:-1]
                levels_up = node.level - 1
                if levels_up > len(pkg_parts):
                    continue
                base_parts = (
                    pkg_parts[: len(pkg_parts) - levels_up] if levels_up > 0 else list(pkg_parts)
                )
                resolved_pkg = (
                    ".".join([*base_parts, node.module]) if node.module else ".".join(base_parts)
                )

            if not resolved_pkg:
                for alias in node.names:
                    if alias.name != "*":
                        _record_direct_kind(direct, alias.name, base_kind)
                        _record_ancestors(
                            alias.name,
                            direct,
                            ancestors,
                            barrel_map,
                            strict_init_ancestors,
                            base_kind,
                        )
                continue

            for alias in node.names:
                if alias.name == "*":
                    _record_direct_kind(direct, resolved_pkg, base_kind)
                    _record_ancestors(
                        resolved_pkg,
                        direct,
                        ancestors,
                        barrel_map,
                        strict_init_ancestors,
                        base_kind,
                    )
                elif resolved_pkg in barrel_map:
                    target_mod = resolve_barrel_target(
                        resolved_pkg, alias.name, barrel_map, known_src_modules
                    )
                    if target_mod is not None:
                        target_kind = (
                            "lazy_import"
                            if is_lazy
                            else ("barrel_reexport" if target_mod != resolved_pkg else "import")
                        )
                        _record_direct_kind(direct, target_mod, target_kind)
                        _record_ancestors(
                            target_mod,
                            direct,
                            ancestors,
                            barrel_map,
                            strict_init_ancestors,
                            base_kind,
                        )
                        if target_mod != resolved_pkg:
                            ancestors.add(resolved_pkg)
                            if _should_subscribe_ancestor(
                                resolved_pkg, barrel_map, strict_init_ancestors
                            ):
                                _record_direct_kind(direct, resolved_pkg, base_kind)
                        _record_ancestors(
                            resolved_pkg,
                            direct,
                            ancestors,
                            barrel_map,
                            strict_init_ancestors,
                            base_kind,
                        )
                    else:
                        _record_direct_kind(direct, resolved_pkg, base_kind)
                        _record_direct_kind(direct, f"{resolved_pkg}.{alias.name}", base_kind)
                        _record_ancestors(
                            resolved_pkg,
                            direct,
                            ancestors,
                            barrel_map,
                            strict_init_ancestors,
                            base_kind,
                        )
                else:
                    candidate_submod = f"{resolved_pkg}.{alias.name}"
                    if candidate_submod in known_src_modules:
                        _record_direct_kind(direct, candidate_submod, base_kind)
                        _record_ancestors(
                            candidate_submod,
                            direct,
                            ancestors,
                            barrel_map,
                            strict_init_ancestors,
                            base_kind,
                        )
                    else:
                        _record_direct_kind(direct, resolved_pkg, base_kind)
                        _record_direct_kind(direct, candidate_submod, base_kind)
                        _record_ancestors(
                            resolved_pkg,
                            direct,
                            ancestors,
                            barrel_map,
                            strict_init_ancestors,
                            base_kind,
                        )

    return direct, ancestors


def _resolve_symbol_imports(
    raw_symbols: dict[str, str],
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
) -> dict[str, str]:
    """Rewrite barrel-imported `pkg.Sym` entries to `concrete_owning_mod.Sym`."""
    if not barrel_map:
        return raw_symbols
    resolved: dict[str, str] = {}
    for local_name, dotted_target in raw_symbols.items():
        if "." in dotted_target:
            pkg_mod, orig_sym = dotted_target.rsplit(".", 1)
            if pkg_mod in barrel_map:
                target_mod = resolve_barrel_target(pkg_mod, orig_sym, barrel_map, known_src_modules)
                if target_mod is not None and target_mod != pkg_mod:
                    if target_mod == dotted_target:
                        resolved[local_name] = target_mod
                    else:
                        resolved[local_name] = f"{target_mod}.{orig_sym}"
                    continue
        resolved[local_name] = dotted_target
    return resolved


def _record_import_edge_kind(
    edge_kinds: dict[tuple[str, Path], str],
    mod_name: str,
    consumer_path: Path,
    kind: str,
) -> None:
    key = (mod_name, consumer_path)
    existing = edge_kinds.get(key)
    if existing is None or _EDGE_KIND_PRIORITY.get(kind, 99) < _EDGE_KIND_PRIORITY.get(
        existing, 99
    ):
        edge_kinds[key] = kind


def _build_graph_and_context(
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
    di_cfg: DIConfig | None = None,
    *,
    build_context: bool = True,
    strict_init_ancestors: bool = False,
    ignore_lazy_imports_in: Sequence[str] = (),
) -> tuple[
    dict[str, set[Path]],
    dict[str, set[Path]],
    dict[tuple[str, Path], str],
    AnalysisContext | None,
]:
    resolved_worktree = worktree_root.resolve()
    resolved_src_roots = tuple(r.resolve() for r in src_roots)
    resolved_test_roots = tuple(r.resolve() for r in test_roots)

    reverse_graph: dict[str, set[Path]] = defaultdict(set)
    ancestor_graph: dict[str, set[Path]] = defaultdict(set)
    import_edge_kinds: dict[tuple[str, Path], str] = {}
    parsed_trees: dict[Path, ast.AST | None] = {}
    seen_src: set[Path] = set()
    seen_test: set[Path] = set()

    modules: dict[str, ModuleInfo] = {}
    modules_by_path: dict[Path, ModuleInfo] = {}
    known_src_modules: set[str] = set()
    barrel_map: dict[str, BarrelExports] = {}
    src_entries: list[tuple[Path, str, bool, bool, ast.AST]] = []

    def _get_tree(resolved: Path) -> ast.AST | None:
        if resolved not in parsed_trees:
            parsed_trees[resolved] = _parse_file(resolved)
        return parsed_trees[resolved]

    # Pass 1: parse src files once, populate known_src_modules and barrel_map.
    for src_root in resolved_src_roots:
        for resolved in iter_python_files(src_root):
            if resolved in seen_src:
                continue
            seen_src.add(resolved)
            tree = _get_tree(resolved)
            if tree is None:
                continue
            mod_name = path_to_module(resolved, src_root)
            is_pkg = resolved.name == "__init__.py"
            _, _, is_test_primary = _classify_path(
                resolved, resolved_src_roots, resolved_test_roots
            )
            is_src_module = not is_test_primary and resolved.name != "conftest.py"
            if is_src_module and mod_name:
                known_src_modules.add(mod_name)
                if is_pkg:
                    barrel_map[mod_name] = extract_init_exports(tree, mod_name)
            src_entries.append((resolved, mod_name, is_pkg, is_src_module, tree))

    known_src_frozen = frozenset(known_src_modules)

    # Pass 2: build two-tier reverse/ancestor graphs and barrel-aware ModuleInfo.
    for resolved, mod_name, is_pkg, is_src_module, tree in src_entries:
        ignore_lazy = _matches_any_glob(resolved, resolved_worktree, ignore_lazy_imports_in)
        direct_targets, ancestor_targets = _extract_import_edges_from_tree(
            tree,
            current_module=mod_name,
            is_package=is_pkg,
            barrel_map=barrel_map,
            known_src_modules=known_src_frozen,
            strict_init_ancestors=strict_init_ancestors,
            ignore_lazy_imports=ignore_lazy,
        )
        for imp, kind in direct_targets.items():
            reverse_graph[imp].add(resolved)
            _record_import_edge_kind(import_edge_kinds, imp, resolved, kind)
        for anc in ancestor_targets:
            ancestor_graph[anc].add(resolved)

        if build_context and is_src_module:
            sym_imports = _resolve_symbol_imports(
                extract_symbol_imports(
                    tree,
                    current_module=mod_name,
                    is_package=is_pkg,
                    ignore_lazy_imports=ignore_lazy,
                ),
                barrel_map,
                known_src_frozen,
            )
            info = ModuleInfo(
                path=resolved,
                module_name=mod_name,
                is_package=is_pkg,
                is_test=False,
                tree=tree,
                symbol_imports=sym_imports,
                barrel_map=barrel_map,
            )
            modules_by_path[resolved] = info
            if mod_name:
                modules[mod_name] = info

    for test_root in resolved_test_roots:
        for resolved in iter_python_files(test_root):
            if resolved in seen_test:
                continue
            seen_test.add(resolved)
            tree = _get_tree(resolved)
            if tree is None:
                continue
            is_pkg = resolved.name == "__init__.py"
            ignore_lazy = _matches_any_glob(resolved, resolved_worktree, ignore_lazy_imports_in)
            mod_names = _test_module_names(resolved, resolved_worktree, test_root)
            direct_targets = {}
            ancestor_targets = set()
            if not mod_names:
                direct_targets, ancestor_targets = _extract_import_edges_from_tree(
                    tree,
                    current_module=None,
                    is_package=is_pkg,
                    barrel_map=barrel_map,
                    known_src_modules=known_src_frozen,
                    strict_init_ancestors=strict_init_ancestors,
                    ignore_lazy_imports=ignore_lazy,
                )
            else:
                for mod_name in mod_names:
                    d_targets, a_targets = _extract_import_edges_from_tree(
                        tree,
                        current_module=mod_name,
                        is_package=is_pkg,
                        barrel_map=barrel_map,
                        known_src_modules=known_src_frozen,
                        strict_init_ancestors=strict_init_ancestors,
                        ignore_lazy_imports=ignore_lazy,
                    )
                    for imp, kind in d_targets.items():
                        _record_direct_kind(direct_targets, imp, kind)
                    ancestor_targets |= a_targets
            for imp, kind in direct_targets.items():
                reverse_graph[imp].add(resolved)
                _record_import_edge_kind(import_edge_kinds, imp, resolved, kind)
            for anc in ancestor_targets:
                ancestor_graph[anc].add(resolved)

            if build_context and resolved not in modules_by_path:
                primary_mod = mod_names[0] if mod_names else ""
                sym_imports = _resolve_symbol_imports(
                    extract_symbol_imports(
                        tree,
                        current_module=primary_mod or None,
                        is_package=is_pkg,
                        ignore_lazy_imports=ignore_lazy,
                    ),
                    barrel_map,
                    known_src_frozen,
                )
                info = ModuleInfo(
                    path=resolved,
                    module_name=primary_mod,
                    is_package=is_pkg,
                    is_test=True,
                    tree=tree,
                    symbol_imports=sym_imports,
                    barrel_map=barrel_map,
                )
                modules_by_path[resolved] = info
                for mname in mod_names:
                    if mname and mname not in modules:
                        modules[mname] = info

    root_conftest = (resolved_worktree / "conftest.py").resolve()
    if root_conftest.is_file() and root_conftest not in seen_test:
        tree = _get_tree(root_conftest)
        if tree is not None:
            ignore_lazy = _matches_any_glob(
                root_conftest, resolved_worktree, ignore_lazy_imports_in
            )
            direct_targets, ancestor_targets = _extract_import_edges_from_tree(
                tree,
                current_module="conftest",
                is_package=False,
                barrel_map=barrel_map,
                known_src_modules=known_src_frozen,
                strict_init_ancestors=strict_init_ancestors,
                ignore_lazy_imports=ignore_lazy,
            )
            for imp, kind in direct_targets.items():
                reverse_graph[imp].add(root_conftest)
                _record_import_edge_kind(import_edge_kinds, imp, root_conftest, kind)
            for anc in ancestor_targets:
                ancestor_graph[anc].add(root_conftest)
            if build_context and root_conftest not in modules_by_path:
                sym_imports = _resolve_symbol_imports(
                    extract_symbol_imports(
                        tree,
                        current_module="conftest",
                        is_package=False,
                        ignore_lazy_imports=ignore_lazy,
                    ),
                    barrel_map,
                    known_src_frozen,
                )
                info = ModuleInfo(
                    path=root_conftest,
                    module_name="conftest",
                    is_package=False,
                    is_test=True,
                    tree=tree,
                    symbol_imports=sym_imports,
                    barrel_map=barrel_map,
                )
                modules_by_path[root_conftest] = info
                if "conftest" not in modules:
                    modules["conftest"] = info

    if not build_context:
        return reverse_graph, ancestor_graph, import_edge_kinds, None

    effective_di = di_cfg if di_cfg is not None else DIConfig()
    ctx = AnalysisContext(
        worktree_root=resolved_worktree,
        src_roots=resolved_src_roots,
        test_roots=resolved_test_roots,
        modules=modules,
        modules_by_path=modules_by_path,
        known_src_modules=known_src_frozen,
        ignored_bases=effective_di.effective_ignored_bases,
        container_modules=effective_di.container_modules,
    )
    return reverse_graph, ancestor_graph, import_edge_kinds, ctx


def build_reverse_dependency_graph(
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
    *,
    strict_init_ancestors: bool = False,
) -> dict[str, set[Path]]:
    """Build `imported_module -> {resolved_paths_that_import_it}` across src and test roots."""
    reverse_graph, _, _, _ = _build_graph_and_context(
        worktree_root,
        src_roots,
        test_roots,
        build_context=False,
        strict_init_ancestors=strict_init_ancestors,
    )
    return reverse_graph


def build_analysis_context(
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
    di_cfg: DIConfig | None = None,
) -> AnalysisContext:
    """Build a single-pass read-only `AnalysisContext` for DI adapters."""
    _, _, _, ctx = _build_graph_and_context(
        worktree_root,
        src_roots,
        test_roots,
        di_cfg=di_cfg,
        build_context=True,
    )
    if ctx is None:  # pragma: no cover - defensive typing guard
        raise RuntimeError("Failed to build AnalysisContext")
    return ctx


def _is_module_target(target: str, known_src_modules: frozenset[str]) -> bool:
    if target in known_src_modules:
        return True
    return "/" not in target and "\\" not in target and not target.endswith(".py")


def _reconstruct_trace(
    test_rel: str,
    parent: Mapping[str, tuple[str | None, str, str]],
) -> tuple[TraceStep, ...]:
    entry = parent.get(test_rel)
    if entry is None:
        return ()
    prev_node, edge_kind, detail = entry
    if prev_node is None:
        return (TraceStep(source=test_rel, target=test_rel, edge_kind=edge_kind, detail=detail),)

    reversed_steps: list[TraceStep] = []
    seen: set[str] = {test_rel}
    cur = test_rel
    while True:
        cur_entry = parent.get(cur)
        if cur_entry is None:
            break
        p_node, e_kind, e_detail = cur_entry
        if p_node is None:
            break
        reversed_steps.append(
            TraceStep(source=p_node, target=cur, edge_kind=e_kind, detail=e_detail)
        )
        if p_node in seen:
            break
        seen.add(p_node)
        cur = p_node

    reversed_steps.reverse()
    return tuple(reversed_steps)


def _compute_top_hubs(traces: Mapping[str, tuple[TraceStep, ...]]) -> tuple[HubStat, ...]:
    hub_tests: dict[str, set[str]] = defaultdict(set)
    hub_edge_kind: dict[str, str] = {}

    for test_rel, steps in traces.items():
        for step in steps:
            if step.target == test_rel:
                continue
            if step.edge_kind in _DI_EDGE_KINDS:
                hub_key = f"{step.edge_kind}:{step.target}"
            else:
                hub_key = step.target
            hub_tests[hub_key].add(test_rel)
            hub_edge_kind.setdefault(hub_key, step.edge_kind)

    ranked = sorted(hub_tests.items(), key=lambda item: (-len(item[1]), item[0]))[:3]
    return tuple(
        HubStat(node=node, count=len(test_set), edge_kind=hub_edge_kind[node])
        for node, test_set in ranked
    )


def analyze_impact_graph_detailed(
    changed_files: frozenset[Path],
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
    di_cfg: DIConfig | None = None,
    generated_bindings: GeneratedBindings | None = None,
    bindings_file_loaded: bool = False,
    *,
    strict_init_ancestors: bool = False,
    test_file_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS,
    changed_lines: Mapping[Path, frozenset[int] | None] | None = None,
    symbol_level_diff: bool = True,
    boundaries: BoundariesConfig | None = None,
) -> GraphAnalysisResult:
    """Run import + DI reverse-dependency BFS with symbol scoping, boundaries, and provenance."""
    di_enabled = di_cfg is not None and di_cfg.enabled

    if not changed_files:
        if di_cfg is None:
            return GraphAnalysisResult(
                affected_tests=frozenset(),
                di_summary=None,
                traces={},
                top_hubs=(),
            )
        if not di_enabled:
            return GraphAnalysisResult(
                affected_tests=frozenset(),
                di_summary=DIReportSummary(
                    enabled=False,
                    adapters=(),
                    bindings_file_loaded=False,
                    edges_indexed=0,
                    edges_traversed=0,
                    traversed_edges=(),
                ),
                traces={},
                top_hubs=(),
            )
        return GraphAnalysisResult(
            affected_tests=frozenset(),
            di_summary=DIReportSummary(
                enabled=True,
                adapters=(),
                bindings_file_loaded=bindings_file_loaded,
                edges_indexed=0,
                edges_traversed=0,
                traversed_edges=(),
            ),
            traces={},
            top_hubs=(),
        )

    resolved_worktree = worktree_root.resolve()
    resolved_src_roots = [r.resolve() for r in src_roots]
    resolved_test_roots = [r.resolve() for r in test_roots]
    effective_boundaries = boundaries if boundaries is not None else BoundariesConfig()
    ignore_lazy_globs = effective_boundaries.ignore_lazy_imports_in
    stop_traversal_globs = effective_boundaries.stop_traversal_globs

    normalized_changed_lines: dict[Path, frozenset[int] | None] | None = None
    if changed_lines is not None:
        normalized_changed_lines = {
            p.resolve(strict=False): lines for p, lines in changed_lines.items()
        }

    reverse_graph, ancestor_graph, import_edge_kinds, ctx = _build_graph_and_context(
        resolved_worktree,
        resolved_src_roots,
        resolved_test_roots,
        di_cfg=di_cfg,
        build_context=True,
        strict_init_ancestors=strict_init_ancestors,
        ignore_lazy_imports_in=ignore_lazy_globs,
    )

    affected_tests: set[Path] = set()
    dirty_symbols: dict[str, set[str] | None] = {}
    via_subtype_only: set[str] = set()
    in_queue: set[str] = set()
    visited_conftests: set[Path] = set()
    parent: dict[str, tuple[str | None, str, str]] = {}
    queue: deque[str] = deque()
    symbol_graph_cache: dict[Path, ModuleSymbolGraph | None] = {}
    directly_changed_src_modules: set[str] = set()

    def _get_symbol_graph(path: Path) -> ModuleSymbolGraph | None:
        if path in symbol_graph_cache:
            return symbol_graph_cache[path]
        if ctx is None:
            symbol_graph_cache[path] = None
            return None
        mod_info = ctx.modules_by_path.get(path)
        if mod_info is None:
            symbol_graph_cache[path] = None
            return None
        ignore_lazy = _matches_any_glob(path, resolved_worktree, ignore_lazy_globs)
        graph = build_module_symbol_graph(
            mod_info.tree,
            current_module=mod_info.module_name,
            is_package=mod_info.is_package,
            symbol_imports=mod_info.symbol_imports,
            barrel_map=mod_info.barrel_map,
            known_src_modules=ctx.known_src_modules,
            ignore_lazy_imports=ignore_lazy,
        )
        symbol_graph_cache[path] = graph
        return graph

    def _taint_module(
        mod: str,
        new_syms: set[str] | None,
        *,
        via_subtype: bool = False,
        prev_node: str | None = None,
        edge_kind: str = "",
        detail: str = "",
    ) -> None:
        if not mod:
            return
        if mod not in dirty_symbols:
            parent.setdefault(mod, (prev_node, edge_kind, detail))
            if via_subtype:
                via_subtype_only.add(mod)
            dirty_symbols[mod] = None if new_syms is None else set(new_syms)
            in_queue.add(mod)
            queue.append(mod)
            return

        should_reenqueue = False
        if not via_subtype and mod in via_subtype_only:
            via_subtype_only.discard(mod)
            should_reenqueue = True

        existing = dirty_symbols[mod]
        if existing is not None:
            if new_syms is None:
                dirty_symbols[mod] = None
                should_reenqueue = True
            else:
                added = new_syms - existing
                if added:
                    existing.update(added)
                    should_reenqueue = True

        if should_reenqueue and mod not in in_queue:
            in_queue.add(mod)
            queue.append(mod)

    def _register_test_file(
        path: Path,
        test_root: Path,
        *,
        prev_node: str | None,
        edge_kind: str,
        detail: str,
    ) -> None:
        rel_posix = _relative_posix(path, resolved_worktree)
        if path.is_file() and is_test_file(path, resolved_worktree, test_file_globs):
            affected_tests.add(path)
            parent.setdefault(rel_posix, (prev_node, edge_kind, detail))
        for test_mod in _test_module_names(path, resolved_worktree, test_root):
            _taint_module(
                test_mod,
                None,
                via_subtype=False,
                prev_node=prev_node,
                edge_kind=edge_kind,
                detail=detail,
            )

    def _propagate_conftest(conftest_path: Path, *, conftest_node: str) -> None:
        if conftest_path in visited_conftests:
            return
        visited_conftests.add(conftest_path)
        if conftest_path.parent == resolved_worktree:
            for t_root in resolved_test_roots:
                for candidate in sorted(iter_python_files(t_root)):
                    _, test_r, is_test = _classify_path(
                        candidate, resolved_src_roots, resolved_test_roots
                    )
                    if is_test and test_r is not None:
                        _register_test_file(
                            candidate,
                            test_r,
                            prev_node=conftest_node,
                            edge_kind="conftest_subtree",
                            detail="",
                        )
        else:
            for candidate in sorted(iter_python_files(conftest_path.parent)):
                _, test_r, is_test = _classify_path(
                    candidate, resolved_src_roots, resolved_test_roots
                )
                if is_test and test_r is not None:
                    _register_test_file(
                        candidate,
                        test_r,
                        prev_node=conftest_node,
                        edge_kind="conftest_subtree",
                        detail="",
                    )

    def _dispatch_path(
        path: Path,
        *,
        new_syms: set[str] | None,
        prev_node: str | None,
        edge_kind: str,
        detail: str,
    ) -> None:
        normalized = path.resolve(strict=False)
        rel_posix = _relative_posix(normalized, resolved_worktree)
        if normalized.name == "conftest.py":
            parent.setdefault(rel_posix, (prev_node, edge_kind, detail))
            _propagate_conftest(normalized, conftest_node=rel_posix)
            return
        src_root, test_root, is_test_primary = _classify_path(
            normalized, resolved_src_roots, resolved_test_roots
        )
        if src_root is not None:
            _taint_module(
                path_to_module(normalized, src_root),
                new_syms,
                via_subtype=False,
                prev_node=prev_node,
                edge_kind=edge_kind,
                detail=detail,
            )
        if is_test_primary and test_root is not None:
            _register_test_file(
                normalized,
                test_root,
                prev_node=prev_node,
                edge_kind=edge_kind,
                detail=detail,
            )

    sorted_changed = sorted(
        changed_files,
        key=lambda p: _relative_posix(p.resolve(strict=False), resolved_worktree),
    )

    active_adapter_names: tuple[str, ...] = ()
    all_di_edges: list[DIEdge] = []
    di_edge_map: dict[str, list[DIEdge]] = defaultdict(list)

    if di_enabled and di_cfg is not None and ctx is not None:
        active_adapters = resolve_active_adapters(di_cfg)
        active_adapter_names = tuple(
            raw_name
            if isinstance((raw_name := getattr(a, "name", None)), str) and raw_name
            else type(a).__name__
            for a in active_adapters
        )
        all_di_edges = collect_di_edges(ctx, active_adapters)
        seen_edges: set[DIEdge] = set(all_di_edges)

        if generated_bindings is not None:
            for prov, consumers in generated_bindings.module_bindings.items():
                for cons in consumers:
                    edge = DIEdge(
                        provider=prov,
                        consumer=cons,
                        kind="generated_binding",
                        adapter="bindings_file",
                        detail=f"{prov} -> {cons}",
                    )
                    if edge not in seen_edges:
                        seen_edges.add(edge)
                        all_di_edges.append(edge)

            for changed in sorted_changed:
                rel_posix = _relative_posix(changed.resolve(strict=False), resolved_worktree)
                for pattern, targets in generated_bindings.file_deps.items():
                    if not match_glob(rel_posix, pattern):
                        continue
                    parent.setdefault(rel_posix, (None, "direct_change", ""))
                    for target in targets:
                        if _is_module_target(target, ctx.known_src_modules):
                            _taint_module(
                                target,
                                None,
                                via_subtype=False,
                                prev_node=rel_posix,
                                edge_kind="file_dep",
                                detail=pattern,
                            )
                            target_mod = ctx.modules.get(target)
                            if target_mod is not None and target_mod.is_test:
                                _dispatch_path(
                                    target_mod.path,
                                    new_syms=None,
                                    prev_node=rel_posix,
                                    edge_kind="file_dep",
                                    detail=pattern,
                                )
                        else:
                            candidate = (resolved_worktree / target).resolve(strict=False)
                            if candidate.suffix == ".py":
                                _dispatch_path(
                                    candidate,
                                    new_syms=None,
                                    prev_node=rel_posix,
                                    edge_kind="file_dep",
                                    detail=pattern,
                                )

        for edge in all_di_edges:
            di_edge_map[edge.provider].append(edge)

        if di_cfg.max_fanout_warn > 0:
            for provider, edges in di_edge_map.items():
                distinct_consumers = {edge.consumer for edge in edges}
                if len(distinct_consumers) > di_cfg.max_fanout_warn:
                    adapters_str = ", ".join(sorted({edge.adapter for edge in edges}))
                    logger.warning(
                        "pytest-ast-impact: DI provider '%s' (adapters: %s) fans out to %d "
                        "direct consumers (exceeds max_fanout_warn=%d)",
                        provider,
                        adapters_str,
                        len(distinct_consumers),
                        di_cfg.max_fanout_warn,
                    )

            target_adapters: dict[str, set[str]] = defaultdict(set)
            for edge in all_di_edges:
                if isinstance(edge.consumer, str):
                    target_adapters[edge.consumer].add(edge.adapter)
            for target_mod_name, adapters_set in sorted(target_adapters.items()):
                target_fanout = len(reverse_graph.get(target_mod_name, ()))
                if target_fanout > di_cfg.max_fanout_warn:
                    logger.warning(
                        "pytest-ast-impact: DI target '%s' (adapters: %s) fans out to %d "
                        "importers (exceeds max_fanout_warn=%d); consider tuning "
                        "extra_ignored_bases",
                        target_mod_name,
                        ", ".join(sorted(adapters_set)),
                        target_fanout,
                        di_cfg.max_fanout_warn,
                    )

    for changed in sorted_changed:
        if changed.suffix != ".py":
            continue
        normalized = changed.resolve(strict=False)
        src_root, test_root, is_test_primary = _classify_path(
            normalized, resolved_src_roots, resolved_test_roots
        )

        seed_syms: set[str] | None = None
        if (
            symbol_level_diff
            and normalized_changed_lines is not None
            and src_root is not None
            and not is_test_primary
            and normalized.name not in {"__init__.py", "conftest.py"}
            and ctx is not None
        ):
            mod_info = ctx.modules_by_path.get(normalized)
            if mod_info is not None:
                mapped = map_changed_lines_to_symbols(
                    mod_info.tree, normalized_changed_lines.get(normalized)
                )
                if mapped is not None:
                    sym_graph = _get_symbol_graph(normalized)
                    if sym_graph is not None:
                        expanded = sym_graph.expand_local_dirty_symbols(mapped)
                        seed_syms = set(expanded) if expanded is not None else None
                    else:
                        seed_syms = set(mapped)

        if src_root is not None and not is_test_primary and normalized.name != "conftest.py":
            changed_mod = path_to_module(normalized, src_root)
            if changed_mod:
                directly_changed_src_modules.add(changed_mod)

        _dispatch_path(
            normalized,
            new_syms=seed_syms,
            prev_node=None,
            edge_kind="direct_change",
            detail="",
        )

        if normalized.name == "__init__.py":
            if src_root is not None and not is_test_primary:
                pkg_mod = path_to_module(normalized, src_root)
                if pkg_mod:
                    _taint_module(
                        pkg_mod,
                        None,
                        via_subtype=False,
                        prev_node=None,
                        edge_kind="direct_change",
                        detail="",
                    )
                    for consumer_path in sorted(ancestor_graph.get(pkg_mod, ())):
                        _dispatch_path(
                            consumer_path,
                            new_syms=None,
                            prev_node=pkg_mod,
                            edge_kind="import",
                            detail="__init__",
                        )
            elif is_test_primary and test_root is not None:
                for test_pkg_mod in _test_module_names(normalized, resolved_worktree, test_root):
                    _taint_module(
                        test_pkg_mod,
                        None,
                        via_subtype=False,
                        prev_node=None,
                        edge_kind="direct_change",
                        detail="",
                    )
                    for consumer_path in sorted(ancestor_graph.get(test_pkg_mod, ())):
                        _dispatch_path(
                            consumer_path,
                            new_syms=None,
                            prev_node=test_pkg_mod,
                            edge_kind="import",
                            detail="__init__",
                        )

    traversed_edges: list[str] = []
    seen_traversed: set[str] = set()

    while queue:
        current_mod = queue.popleft()
        in_queue.discard(current_mod)
        current_dirty = dirty_symbols.get(current_mod)
        is_via_subtype = current_mod in via_subtype_only

        current_mod_info = ctx.modules.get(current_mod) if ctx is not None else None
        stop_outbound_src_and_di = (
            current_mod_info is not None
            and not current_mod_info.is_test
            and current_mod not in directly_changed_src_modules
            and _matches_any_glob(current_mod_info.path, resolved_worktree, stop_traversal_globs)
        )

        for consumer_path in sorted(reverse_graph.get(current_mod, ())):
            _, _, c_is_test = _classify_path(consumer_path, resolved_src_roots, resolved_test_roots)
            is_test_consumer = c_is_test or consumer_path.name == "conftest.py"

            if stop_outbound_src_and_di and not is_test_consumer:
                continue

            if (
                di_enabled
                and di_cfg is not None
                and di_cfg.prune_sibling_subtypes
                and is_via_subtype
                and not is_test_consumer
                and ctx is not None
            ):
                consumer_mod_info = ctx.modules_by_path.get(consumer_path)
                if consumer_mod_info is not None and is_subtype_only_consumer(
                    consumer_mod_info.tree,
                    current_mod,
                    consumer_mod_info,
                    ctx.known_src_modules,
                ):
                    continue

            propagated_syms: set[str] | None = None
            step_detail = ""
            if symbol_level_diff and current_dirty is not None:
                if is_test_consumer:
                    test_sg = _get_symbol_graph(consumer_path)
                    if test_sg is not None and current_mod in test_sg.imported_from_module:
                        imported_syms = test_sg.imported_from_module[current_mod]
                        if imported_syms is not None:
                            if imported_syms.isdisjoint(current_dirty):
                                continue
                            step_detail = ", ".join(sorted(imported_syms & current_dirty))
                else:
                    consumer_sg = _get_symbol_graph(consumer_path)
                    if consumer_sg is not None:
                        dep_syms: set[str] = set()
                        whole_mod_refs = consumer_sg.inbound_symbol_map.get((current_mod, None))
                        if whole_mod_refs:
                            dep_syms.update(whole_mod_refs)
                        for sym in current_dirty:
                            sym_refs = consumer_sg.inbound_symbol_map.get((current_mod, sym))
                            if sym_refs:
                                dep_syms.update(sym_refs)
                        if not dep_syms:
                            continue
                        if "*" in dep_syms:
                            propagated_syms = None
                            step_detail = "*"
                        else:
                            propagated_syms = dep_syms
                            step_detail = ", ".join(sorted(dep_syms))

            hop_edge_kind = import_edge_kinds.get((current_mod, consumer_path), "import")
            _dispatch_path(
                consumer_path,
                new_syms=propagated_syms,
                prev_node=current_mod,
                edge_kind=hop_edge_kind,
                detail=step_detail,
            )

        if di_enabled and di_cfg is not None and ctx is not None and not stop_outbound_src_and_di:
            for edge in di_edge_map.get(current_mod, ()):
                if edge.kind == "subtype":
                    if di_cfg.subtype_propagation == "off":
                        continue
                    if di_cfg.subtype_propagation == "direct":
                        if edge.provider not in directly_changed_src_modules:
                            continue
                        if symbol_level_diff and current_dirty is not None:
                            cls_name = edge.detail.split("(", 1)[0].strip()
                            if cls_name and cls_name not in current_dirty:
                                continue
                    elif di_cfg.subtype_propagation == "transitive":
                        provider_mod_info = ctx.modules.get(edge.provider)
                        if (
                            edge.provider not in directly_changed_src_modules
                            and provider_mod_info is not None
                            and _matches_any_glob(
                                provider_mod_info.path,
                                resolved_worktree,
                                di_cfg.container_modules,
                            )
                        ):
                            continue

                consumer_label = (
                    _relative_posix(edge.consumer, resolved_worktree)
                    if isinstance(edge.consumer, Path)
                    else edge.consumer
                )
                edge_label = f"{edge.adapter}: {edge.provider} -> {consumer_label}"
                if edge_label not in seen_traversed:
                    seen_traversed.add(edge_label)
                    traversed_edges.append(edge_label)

                edge_via_subtype = edge.kind == "subtype"
                if isinstance(edge.consumer, Path):
                    _dispatch_path(
                        edge.consumer,
                        new_syms=None,
                        prev_node=current_mod,
                        edge_kind=edge.kind,
                        detail=edge.detail,
                    )
                else:
                    _taint_module(
                        edge.consumer,
                        None,
                        via_subtype=edge_via_subtype,
                        prev_node=current_mod,
                        edge_kind=edge.kind,
                        detail=edge.detail,
                    )
                    consumer_mod = ctx.modules.get(edge.consumer)
                    if consumer_mod is not None and consumer_mod.is_test:
                        _dispatch_path(
                            consumer_mod.path,
                            new_syms=None,
                            prev_node=current_mod,
                            edge_kind=edge.kind,
                            detail=edge.detail,
                        )

    traces: dict[str, tuple[TraceStep, ...]] = {}
    for test_path in sorted(affected_tests, key=lambda p: _relative_posix(p, resolved_worktree)):
        test_rel = _relative_posix(test_path, resolved_worktree)
        traces[test_rel] = _reconstruct_trace(test_rel, parent)
    top_hubs = _compute_top_hubs(traces)

    di_summary: DIReportSummary | None
    if di_cfg is None:
        di_summary = None
    elif not di_enabled:
        di_summary = DIReportSummary(
            enabled=False,
            adapters=(),
            bindings_file_loaded=False,
            edges_indexed=0,
            edges_traversed=0,
            traversed_edges=(),
        )
    else:
        di_summary = DIReportSummary(
            enabled=True,
            adapters=active_adapter_names,
            bindings_file_loaded=bindings_file_loaded,
            edges_indexed=len(all_di_edges),
            edges_traversed=len(traversed_edges),
            traversed_edges=tuple(traversed_edges),
        )

    return GraphAnalysisResult(
        affected_tests=frozenset(affected_tests),
        di_summary=di_summary,
        traces=traces,
        top_hubs=top_hubs,
    )


def analyze_impact_graph(
    changed_files: frozenset[Path],
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
    di_cfg: DIConfig | None = None,
    generated_bindings: GeneratedBindings | None = None,
    bindings_file_loaded: bool = False,
    *,
    strict_init_ancestors: bool = False,
    test_file_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS,
) -> tuple[frozenset[Path], DIReportSummary | None]:
    """Run import + optional DI-aware reverse-dependency BFS and return affected tests."""
    result = analyze_impact_graph_detailed(
        changed_files=changed_files,
        worktree_root=worktree_root,
        src_roots=src_roots,
        test_roots=test_roots,
        di_cfg=di_cfg,
        generated_bindings=generated_bindings,
        bindings_file_loaded=bindings_file_loaded,
        strict_init_ancestors=strict_init_ancestors,
        test_file_globs=test_file_globs,
    )
    return (result.affected_tests, result.di_summary)


def find_affected_test_files(
    changed_files: frozenset[Path],
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
    *,
    strict_init_ancestors: bool = False,
    test_file_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS,
) -> frozenset[Path]:
    """Traverse reverse import graph via BFS to find all impacted test files."""
    affected, _ = analyze_impact_graph(
        changed_files=changed_files,
        worktree_root=worktree_root,
        src_roots=src_roots,
        test_roots=test_roots,
        di_cfg=None,
        strict_init_ancestors=strict_init_ancestors,
        test_file_globs=test_file_globs,
    )
    return affected
