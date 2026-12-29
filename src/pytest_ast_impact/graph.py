"""Static Python AST import extraction and reverse-dependency graph traversal."""

from __future__ import annotations

import ast
import logging
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from pathlib import Path

from pytest_ast_impact.barrel import (
    BarrelExports,
    extract_init_exports,
    resolve_barrel_target,
)
from pytest_ast_impact.config import (
    DEFAULT_TEST_FILE_GLOBS,
    DIConfig,
    DIReportSummary,
    is_test_file,
    iter_python_files,
    match_glob,
)
from pytest_ast_impact.di import collect_di_edges, resolve_active_adapters
from pytest_ast_impact.di.base import AnalysisContext, DIEdge, GeneratedBindings, ModuleInfo

logger = logging.getLogger(__name__)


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


def extract_symbol_imports(
    tree: ast.AST,
    current_module: str | None = None,
    is_package: bool = False,
) -> dict[str, str]:
    """Build a local-alias to resolved dotted-symbol map from an AST."""
    symbols: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "*":
                    continue
                if alias.asname:
                    symbols[alias.asname] = alias.name
                else:
                    top_level = alias.name.split(".", 1)[0]
                    symbols[top_level] = top_level
        elif isinstance(node, ast.ImportFrom):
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
    direct: set[str],
    ancestors: set[str],
    barrel_map: Mapping[str, BarrelExports],
    strict_init_ancestors: bool,
) -> None:
    for anc in _proper_ancestors(module_name):
        ancestors.add(anc)
        if _should_subscribe_ancestor(anc, barrel_map, strict_init_ancestors):
            direct.add(anc)


def _extract_import_edges_from_tree(
    tree: ast.AST,
    *,
    current_module: str | None = None,
    is_package: bool = False,
    barrel_map: Mapping[str, BarrelExports],
    known_src_modules: frozenset[str],
    strict_init_ancestors: bool = False,
) -> tuple[set[str], set[str]]:
    """Extract `(direct_targets, ancestor_targets)` from an AST with barrel resolution."""
    direct: set[str] = set()
    ancestors: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name
                if not mod:
                    continue
                direct.add(mod)
                _record_ancestors(mod, direct, ancestors, barrel_map, strict_init_ancestors)
        elif isinstance(node, ast.ImportFrom):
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
                        direct.add(alias.name)
                        _record_ancestors(
                            alias.name, direct, ancestors, barrel_map, strict_init_ancestors
                        )
                continue

            for alias in node.names:
                if alias.name == "*":
                    direct.add(resolved_pkg)
                    _record_ancestors(
                        resolved_pkg, direct, ancestors, barrel_map, strict_init_ancestors
                    )
                elif resolved_pkg in barrel_map:
                    target_mod = resolve_barrel_target(
                        resolved_pkg, alias.name, barrel_map, known_src_modules
                    )
                    if target_mod is not None:
                        direct.add(target_mod)
                        _record_ancestors(
                            target_mod, direct, ancestors, barrel_map, strict_init_ancestors
                        )
                        if target_mod != resolved_pkg:
                            ancestors.add(resolved_pkg)
                            if _should_subscribe_ancestor(
                                resolved_pkg, barrel_map, strict_init_ancestors
                            ):
                                direct.add(resolved_pkg)
                        _record_ancestors(
                            resolved_pkg, direct, ancestors, barrel_map, strict_init_ancestors
                        )
                    else:
                        direct.add(resolved_pkg)
                        direct.add(f"{resolved_pkg}.{alias.name}")
                        _record_ancestors(
                            resolved_pkg, direct, ancestors, barrel_map, strict_init_ancestors
                        )
                else:
                    candidate_submod = f"{resolved_pkg}.{alias.name}"
                    if candidate_submod in known_src_modules:
                        direct.add(candidate_submod)
                        _record_ancestors(
                            candidate_submod, direct, ancestors, barrel_map, strict_init_ancestors
                        )
                    else:
                        direct.add(resolved_pkg)
                        direct.add(candidate_submod)
                        _record_ancestors(
                            resolved_pkg, direct, ancestors, barrel_map, strict_init_ancestors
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


def _build_graph_and_context(
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
    di_cfg: DIConfig | None = None,
    *,
    build_context: bool = True,
    strict_init_ancestors: bool = False,
) -> tuple[dict[str, set[Path]], dict[str, set[Path]], AnalysisContext | None]:
    resolved_worktree = worktree_root.resolve()
    resolved_src_roots = tuple(r.resolve() for r in src_roots)
    resolved_test_roots = tuple(r.resolve() for r in test_roots)

    reverse_graph: dict[str, set[Path]] = defaultdict(set)
    ancestor_graph: dict[str, set[Path]] = defaultdict(set)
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
        direct_targets, ancestor_targets = _extract_import_edges_from_tree(
            tree,
            current_module=mod_name,
            is_package=is_pkg,
            barrel_map=barrel_map,
            known_src_modules=known_src_frozen,
            strict_init_ancestors=strict_init_ancestors,
        )
        for imp in direct_targets:
            reverse_graph[imp].add(resolved)
        for anc in ancestor_targets:
            ancestor_graph[anc].add(resolved)

        if build_context and is_src_module:
            sym_imports = _resolve_symbol_imports(
                extract_symbol_imports(tree, current_module=mod_name, is_package=is_pkg),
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
            mod_names = _test_module_names(resolved, resolved_worktree, test_root)
            direct_targets = set()
            ancestor_targets = set()
            if not mod_names:
                direct_targets, ancestor_targets = _extract_import_edges_from_tree(
                    tree,
                    current_module=None,
                    is_package=is_pkg,
                    barrel_map=barrel_map,
                    known_src_modules=known_src_frozen,
                    strict_init_ancestors=strict_init_ancestors,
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
                    )
                    direct_targets |= d_targets
                    ancestor_targets |= a_targets
            for imp in direct_targets:
                reverse_graph[imp].add(resolved)
            for anc in ancestor_targets:
                ancestor_graph[anc].add(resolved)

            if build_context and resolved not in modules_by_path:
                primary_mod = mod_names[0] if mod_names else ""
                sym_imports = _resolve_symbol_imports(
                    extract_symbol_imports(
                        tree,
                        current_module=primary_mod or None,
                        is_package=is_pkg,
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
            direct_targets, ancestor_targets = _extract_import_edges_from_tree(
                tree,
                current_module="conftest",
                is_package=False,
                barrel_map=barrel_map,
                known_src_modules=known_src_frozen,
                strict_init_ancestors=strict_init_ancestors,
            )
            for imp in direct_targets:
                reverse_graph[imp].add(root_conftest)
            for anc in ancestor_targets:
                ancestor_graph[anc].add(root_conftest)
            if build_context and root_conftest not in modules_by_path:
                sym_imports = _resolve_symbol_imports(
                    extract_symbol_imports(tree, current_module="conftest", is_package=False),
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
        return reverse_graph, ancestor_graph, None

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
    return reverse_graph, ancestor_graph, ctx


def build_reverse_dependency_graph(
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
    *,
    strict_init_ancestors: bool = False,
) -> dict[str, set[Path]]:
    """Build `imported_module -> {resolved_paths_that_import_it}` across src and test roots."""
    reverse_graph, _, _ = _build_graph_and_context(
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
    _, _, ctx = _build_graph_and_context(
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
    di_enabled = di_cfg is not None and di_cfg.enabled

    if not changed_files:
        if di_cfg is None:
            return (frozenset(), None)
        if not di_enabled:
            return (
                frozenset(),
                DIReportSummary(
                    enabled=False,
                    adapters=(),
                    bindings_file_loaded=False,
                    edges_indexed=0,
                    edges_traversed=0,
                    traversed_edges=(),
                ),
            )
        return (
            frozenset(),
            DIReportSummary(
                enabled=True,
                adapters=(),
                bindings_file_loaded=bindings_file_loaded,
                edges_indexed=0,
                edges_traversed=0,
                traversed_edges=(),
            ),
        )

    resolved_worktree = worktree_root.resolve()
    resolved_src_roots = [r.resolve() for r in src_roots]
    resolved_test_roots = [r.resolve() for r in test_roots]

    reverse_graph, ancestor_graph, ctx = _build_graph_and_context(
        resolved_worktree,
        resolved_src_roots,
        resolved_test_roots,
        di_cfg=di_cfg,
        build_context=di_enabled,
        strict_init_ancestors=strict_init_ancestors,
    )

    affected_tests: set[Path] = set()
    visited: set[str] = set()
    visited_conftests: set[Path] = set()
    queue: deque[str] = deque()

    def _enqueue(mod: str) -> None:
        if mod and mod not in visited:
            visited.add(mod)
            queue.append(mod)

    def _register_test_file(path: Path, test_root: Path) -> None:
        if path.is_file() and is_test_file(path, resolved_worktree, test_file_globs):
            affected_tests.add(path)
        for test_mod in _test_module_names(path, resolved_worktree, test_root):
            _enqueue(test_mod)

    def _propagate_conftest(conftest_path: Path) -> None:
        if conftest_path in visited_conftests:
            return
        visited_conftests.add(conftest_path)
        if conftest_path.parent == resolved_worktree:
            for t_root in resolved_test_roots:
                for candidate in iter_python_files(t_root):
                    src_r, test_r, is_test = _classify_path(
                        candidate, resolved_src_roots, resolved_test_roots
                    )
                    del src_r
                    if is_test and test_r is not None:
                        _register_test_file(candidate, test_r)
        else:
            for candidate in iter_python_files(conftest_path.parent):
                _, test_r, is_test = _classify_path(
                    candidate, resolved_src_roots, resolved_test_roots
                )
                if is_test and test_r is not None:
                    _register_test_file(candidate, test_r)

    def _dispatch_path(path: Path) -> None:
        normalized = path.resolve(strict=False)
        if normalized.name == "conftest.py":
            _propagate_conftest(normalized)
            return
        src_root, test_root, is_test_primary = _classify_path(
            normalized, resolved_src_roots, resolved_test_roots
        )
        if src_root is not None:
            _enqueue(path_to_module(normalized, src_root))
        if is_test_primary and test_root is not None:
            _register_test_file(normalized, test_root)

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

            for changed in changed_files:
                rel_posix = _relative_posix(changed.resolve(strict=False), resolved_worktree)
                for pattern, targets in generated_bindings.file_deps.items():
                    if not match_glob(rel_posix, pattern):
                        continue
                    for target in targets:
                        if _is_module_target(target, ctx.known_src_modules):
                            _enqueue(target)
                            target_mod = ctx.modules.get(target)
                            if target_mod is not None and target_mod.is_test:
                                _dispatch_path(target_mod.path)
                        else:
                            candidate = (resolved_worktree / target).resolve(strict=False)
                            if candidate.suffix == ".py":
                                _dispatch_path(candidate)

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

    for changed in changed_files:
        if changed.suffix != ".py":
            continue
        _dispatch_path(changed)
        normalized = changed.resolve(strict=False)
        if normalized.name == "__init__.py":
            src_root, test_root, is_test_primary = _classify_path(
                normalized, resolved_src_roots, resolved_test_roots
            )
            if src_root is not None and not is_test_primary:
                pkg_mod = path_to_module(normalized, src_root)
                if pkg_mod:
                    _enqueue(pkg_mod)
                    for consumer_path in ancestor_graph.get(pkg_mod, ()):
                        _dispatch_path(consumer_path)
            elif is_test_primary and test_root is not None:
                for test_pkg_mod in _test_module_names(normalized, resolved_worktree, test_root):
                    _enqueue(test_pkg_mod)
                    for consumer_path in ancestor_graph.get(test_pkg_mod, ()):
                        _dispatch_path(consumer_path)

    traversed_edges: list[str] = []
    seen_traversed: set[str] = set()

    while queue:
        current_mod = queue.popleft()
        for consumer_path in reverse_graph.get(current_mod, ()):
            _dispatch_path(consumer_path)

        if di_enabled and ctx is not None:
            for edge in di_edge_map.get(current_mod, ()):
                consumer_label = (
                    _relative_posix(edge.consumer, resolved_worktree)
                    if isinstance(edge.consumer, Path)
                    else edge.consumer
                )
                edge_label = f"{edge.adapter}: {edge.provider} -> {consumer_label}"
                if edge_label not in seen_traversed:
                    seen_traversed.add(edge_label)
                    traversed_edges.append(edge_label)

                if isinstance(edge.consumer, Path):
                    _dispatch_path(edge.consumer)
                else:
                    _enqueue(edge.consumer)
                    consumer_mod = ctx.modules.get(edge.consumer)
                    if consumer_mod is not None and consumer_mod.is_test:
                        _dispatch_path(consumer_mod.path)

    if di_cfg is None:
        return (frozenset(affected_tests), None)

    if not di_enabled:
        return (
            frozenset(affected_tests),
            DIReportSummary(
                enabled=False,
                adapters=(),
                bindings_file_loaded=False,
                edges_indexed=0,
                edges_traversed=0,
                traversed_edges=(),
            ),
        )

    return (
        frozenset(affected_tests),
        DIReportSummary(
            enabled=True,
            adapters=active_adapter_names,
            bindings_file_loaded=bindings_file_loaded,
            edges_indexed=len(all_di_edges),
            edges_traversed=len(traversed_edges),
            traversed_edges=tuple(traversed_edges),
        ),
    )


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
