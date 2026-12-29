"""Static Python AST import extraction and reverse-dependency graph traversal."""

from __future__ import annotations

import ast
import logging
from collections import defaultdict, deque
from collections.abc import Sequence
from pathlib import Path

from pytest_ast_impact.config import iter_python_files

logger = logging.getLogger(__name__)

_NON_TEST_FILENAMES: frozenset[str] = frozenset({"conftest.py", "__init__.py"})


def path_to_module(path: Path, root: Path) -> str:
    """Convert `<root>/pkg/core/auth.py` to `'pkg.core.auth'` (stripping `.__init__`)."""
    rel = path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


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


def build_reverse_dependency_graph(
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
) -> dict[str, set[Path]]:
    """Build `imported_module -> {resolved_paths_that_import_it}` across src and test roots."""
    resolved_worktree = worktree_root.resolve()
    resolved_src_roots = [r.resolve() for r in src_roots]
    resolved_test_roots = [r.resolve() for r in test_roots]

    reverse_graph: dict[str, set[Path]] = defaultdict(set)
    parsed_trees: dict[Path, ast.AST | None] = {}
    seen_src: set[Path] = set()
    seen_test: set[Path] = set()

    def _get_tree(resolved: Path) -> ast.AST | None:
        if resolved not in parsed_trees:
            parsed_trees[resolved] = _parse_file(resolved)
        return parsed_trees[resolved]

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
            for imp in _extract_imports_from_tree(
                tree,
                current_module=mod_name,
                is_package=is_pkg,
            ):
                reverse_graph[imp].add(resolved)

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
            imports: set[str] = set()
            if not mod_names:
                imports = _extract_imports_from_tree(tree, current_module=None, is_package=is_pkg)
            else:
                for mod_name in mod_names:
                    imports |= _extract_imports_from_tree(
                        tree,
                        current_module=mod_name,
                        is_package=is_pkg,
                    )
            for imp in imports:
                reverse_graph[imp].add(resolved)

    root_conftest = (resolved_worktree / "conftest.py").resolve()
    if root_conftest.is_file() and root_conftest not in seen_test:
        tree = _get_tree(root_conftest)
        if tree is not None:
            for imp in _extract_imports_from_tree(
                tree, current_module="conftest", is_package=False
            ):
                reverse_graph[imp].add(root_conftest)

    return reverse_graph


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


def find_affected_test_files(
    changed_files: frozenset[Path],
    worktree_root: Path,
    src_roots: Sequence[Path],
    test_roots: Sequence[Path],
) -> frozenset[Path]:
    """Traverse reverse import graph via BFS to find all impacted test files."""
    if not changed_files:
        return frozenset()

    resolved_worktree = worktree_root.resolve()
    resolved_src_roots = [r.resolve() for r in src_roots]
    resolved_test_roots = [r.resolve() for r in test_roots]

    reverse_graph = build_reverse_dependency_graph(
        resolved_worktree,
        resolved_src_roots,
        resolved_test_roots,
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
        if path.is_file() and path.name not in _NON_TEST_FILENAMES:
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

    for changed in changed_files:
        if changed.suffix != ".py":
            continue
        normalized = changed.resolve(strict=False)

        if normalized.name == "conftest.py":
            _propagate_conftest(normalized)
            continue

        src_root, test_root, is_test_primary = _classify_path(
            normalized, resolved_src_roots, resolved_test_roots
        )
        if src_root is not None:
            _enqueue(path_to_module(normalized, src_root))
        if is_test_primary and test_root is not None:
            _register_test_file(normalized, test_root)

    while queue:
        current_mod = queue.popleft()
        for consumer_path in reverse_graph.get(current_mod, ()):
            if consumer_path.name == "conftest.py":
                _propagate_conftest(consumer_path)
                continue

            src_root, test_root, is_test_primary = _classify_path(
                consumer_path, resolved_src_roots, resolved_test_roots
            )
            if src_root is not None:
                _enqueue(path_to_module(consumer_path, src_root))
            if is_test_primary and test_root is not None:
                _register_test_file(consumer_path, test_root)

    return frozenset(affected_tests)
