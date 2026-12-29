# Design Specification: `pytest-ast-impact` `0.3.0` — Barrel Precision, Ancestor Pruning & Diagnostics

**Date:** 2026-12-28
**Status:** Approved (Auto-Reviewed)
**Target Release:** `pytest-ast-impact` `0.3.0`
**Depends On:** [v0.1.0 Core Design Spec](2026-12-28-pytest-ast-impact-design.md), [v0.2.0 DI Adapter Design Spec](2026-12-28-di-adapter-architecture-design.md)
**Runtime Dependencies:** `pytest>=7.0` + Python 3.11+ standard library only (zero new runtime dependencies)

---

## 1. Intent & Context

Evaluation of `pytest-ast-impact==0.2.0` against `jasonwmcswain/stagerail` (134 `test_*.py` files) showed 100% runtime breakage recall and 94%–100% reduction on non-Python/invalidator/test-only edits, but **0.7% reduction (133/134 test files, 157 reported paths)** on all 5 `src/stagerail/**` Python edits. Three concrete root causes drove that fan-out:

1. **Unconditional parent-package prefix pollution:** `_add_module_and_prefixes` in `graph.py` registered every ancestor package (`stagerail`, `stagerail.orchestration`) in `reverse_graph` for every submodule import (`from stagerail.orchestration.engine import Engine`). Whenever any edit reached a barrel `stagerail/__init__.py`, enqueuing `"stagerail"` fanned out to every test in the repository.
2. **Monolithic barrel `__init__.py` collapsing:** `src/stagerail/__init__.py` re-exports unrelated public symbols (`main`, `build_container`, `Container`) as a single undifferentiated node, so editing `stagerail.cli.main` falsely invalidated consumers of `from stagerail import build_container`.
3. **Non-test helpers counted as selected test files:** `_NON_TEST_FILENAMES` only excluded `conftest.py` and `__init__.py`, so `fakes/*.py`, `support.py`, and `helpers.py` under `tests/` inflated `selected_test_files` counts (157 instead of 133).
4. **Silent 0-test selection on unmatched `sync_config_globs`:** Editing a file matching `di.sync_config_globs` (e.g., `config/stagerail.yaml`) that had no static DI bindings silently selected 0 tests without explaining why in `--impact-explain`.

`pytest-ast-impact` `0.3.0` eliminates these four precision and diagnostic gaps while preserving 100% runtime breakage recall, single-pass AST parsing, and zero new runtime dependencies.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Ancestor-prefix pruning with side-effect & direct-edit soundness (Enhancement 1):** Stop subscribing submodule importers (`from a.b.c import X`, `import a.b.c`) to ancestor packages (`a`, `a.b`) unless:
   - `strict_init_ancestors = true` is configured, OR
   - the ancestor's `__init__.py` has top-level executable side effects, OR
   - the ancestor's `__init__.py` itself was directly modified/deleted in `git diff`.
2. **Symbol-level barrel `__init__.py` re-export resolution (Enhancement 2):** Build a lightweight export map for every package `__init__.py` during the single AST pass so `from pkg import build_container` resolves directly to `pkg.composition` rather than `pkg`, eliminating cross-domain fan-out through barrel `__init__.py` files.
3. **Actual test-file filtering for `selected_test_files` (Enhancement 3):** Keep non-test helper modules under `test_roots` (`fakes/*.py`, `support.py`, `helpers.py`) in `reverse_graph` so edits to helpers still propagate to importing tests, while restricting `affected_tests` / `selected_test_files` to files matching `test_file_globs` (default `("test_*.py", "*_test.py")`).
4. **Unmatched `sync_config_globs` diagnostic (Enhancement 4):** Emit a concise `--impact-explain` note (and include `unmatched_sync_configs` in `--impact-report`) whenever a changed file matches `di.sync_config_globs` but has 0 matching `file_deps` bindings and 0 matching `extra_deps` rules.

### Non-Goals
- **Function/symbol-level diff hunk narrowing inside regular `.py` modules:** Barrel resolution applies to package `__init__.py` re-exports; general function-level hunk narrowing inside non-`__init__.py` modules remains a separate future enhancement.
- **Persistent AST parse caching:** Analysis remains stateless and in-memory.

### Anti-Goals
- **Silent false negatives on direct `__init__.py` edits:** Directly editing `pkg/__init__.py` in `git diff` MUST still invalidate all consumers of `pkg` and `pkg.*` (preserving soundness for package-level initialization changes and keeping all existing v0.1/v0.2 tests green).
- **Breaking helper propagation:** Filtering `selected_test_files` to `test_file_globs` must NEVER stop BFS propagation through `tests/helpers.py`, `tests/fakes/*.py`, or `conftest.py`.
- **Re-parsing `.py` files:** Barrel export maps and side-effect detection must reuse the single-pass `ast.AST` already parsed in `graph.py`.

---

## 3. Detailed Component Design

### 3.1 `barrel.py` — Side-Effect Detection & Package Barrel Export Resolution

New module: `src/pytest_ast_impact/barrel.py` (stdlib `ast` only).

#### A. Side-Effect Detection (`has_init_side_effects(tree: ast.AST) -> bool`)
Inspects top-level statements in `tree.body` of an `__init__.py` module and returns `False` (pure/barrel) if every top-level statement is one of:
- Module docstring (`ast.Expr(value=ast.Constant(value=str))` as first statement, or bare string literal)
- `ast.Import`, `ast.ImportFrom`
- `ast.FunctionDef`, `ast.AsyncFunctionDef`, `ast.ClassDef`
- `ast.TypeAlias` (Python 3.12+)
- `ast.Pass`
- `ast.Assign` / `ast.AnnAssign` whose value is `None` or a pure literal/container/name/attribute/type-subscript expression (covers `__all__ = [...]`, `__version__ = "0.3.0"`, `TYPE_ALIAS = ...`, `X = ImportedName`, without executing calls!)
- `ast.If` guarded by `TYPE_CHECKING` (e.g., `if TYPE_CHECKING:` or `if typing.TYPE_CHECKING:`)

Any other top-level statement (especially top-level `ast.Call` like `register_plugins()`, `logging.basicConfig()`, `app.include_router(...)`, `for`/`while`/`with`/`try` with executable calls, `ast.AugAssign`, etc.) returns `True` (has import-time side effects).

#### B. Barrel Export Map (`extract_init_exports` & `resolve_barrel_export`)
```python
@dataclass(frozen=True)
class BarrelExports:
    """Export metadata for a single package `__init__.py`."""

    package_module: str
    has_side_effects: bool
    reexports: Mapping[
        str, str
    ]  # exported_name -> resolved dotted target (e.g. {"build_container": "pkg.composition.build_container"})
    local_defs: frozenset[
        str
    ]  # names defined directly in __init__.py (def, class, Assign/AnnAssign target)
    has_star_import: bool  # True if __init__.py contains `from ... import *`
```

- `extract_init_exports(tree: ast.AST, package_module: str) -> BarrelExports`:
  - Walks top-level statements (plus `if TYPE_CHECKING:` / `try` blocks conservatively):
    - `from pkg.sub import sym [as alias]` / `from .sub import sym [as alias]` → records `reexports[alias or sym] = f"{resolved_mod}.{sym}"`
    - `from . import sub [as alias]` → records `reexports[alias or sub] = f"{package_module}.{sub}"`
    - `import pkg.sub as alias` → records `reexports[alias] = "pkg.sub"`
    - `from ... import *` → sets `has_star_import = True`
    - `def foo`, `async def foo`, `class Foo`, `Foo = ...`, `Foo: T = ...` (when not simply aliasing an imported name in `reexports`) → adds `foo` / `Foo` to `local_defs` (excluding `__all__`).
- `resolve_barrel_target(package_module: str, symbol: str, barrel_map: Mapping[str, BarrelExports], known_src_modules: frozenset[str]) -> str | None`:
  - Follows `barrel_map` re-export chains (with a `visited: set[tuple[str, str]]` cycle guard!) to find the concrete owning module in `known_src_modules`:
    1. If `f"{package_module}.{symbol}"` is itself in `known_src_modules` (a direct submodule imported via `from pkg import submod`), returns `f"{package_module}.{symbol}"`.
    2. Look up `barrel = barrel_map.get(package_module)`. If missing, return `None` (caller falls back to `package_module`).
    3. If `symbol in barrel.local_defs`: return `None` (defined directly in `__init__.py` → caller keeps dependency on `package_module`).
    4. If `symbol in barrel.reexports`: let `target = barrel.reexports[symbol]`. Map `target` via longest-prefix match against `known_src_modules` to `target_mod`. If `target_mod` is another package in `barrel_map` and `target` has a trailing symbol segment (`target_sym`), recurse into `(target_mod, target_sym)`. Otherwise return `target_mod`.
    5. Otherwise return `None` (cannot statically resolve → caller falls back safely to `package_module`).

### 3.2 `config.py` — New Configuration Options & `ImpactPlan` Field

Add to `PluginConfig` (parsed from `[tool.pytest_ast_impact]` in `pyproject.toml`):
- `strict_init_ancestors: bool = False` — When `False` (default), ancestor packages of submodule imports are only subscribed if their `__init__.py` has top-level side effects or is directly modified in `git diff`. Set `True` to restore v0.2.0 unconditional parent-package prefix edges.
- `test_file_globs: tuple[str, ...] = ("test_*.py", "*_test.py")` — Basename/relative glob patterns identifying actual test modules under `test_roots`. Only files matching `test_file_globs` are added to `selected_test_files` (helper modules under `test_roots` remain in `reverse_graph` for transitive BFS propagation).

Add helper:
- `is_test_file(path: Path, worktree_root: Path, test_file_globs: Sequence[str]) -> bool`:
  - Returns `False` for `conftest.py` and `__init__.py` or non-`.py` files.
  - For each pattern in `test_file_globs`: if `"/"` not in pattern, matches `match_glob(path.name, pattern)`; else matches `match_glob(rel_posix, pattern)`.

Add to `ImpactPlan`:
- `unmatched_sync_configs: tuple[str, ...] = ()` — Sorted worktree-relative POSIX paths of changed files that matched `di.sync_config_globs` but were not referenced by any `generated_bindings.file_deps` or `extra_deps` rule.

### 3.3 `graph.py` — Ancestor Pruning, Barrel Resolution & Test-File Filtering

1. **Single-pass barrel index:** During `_build_graph_and_context()`, whenever a `src` file is `__init__.py`, compute `barrel_map[mod_name] = extract_init_exports(tree, mod_name)` using the already-parsed `tree`.
2. **Two-tier reverse import edges:**
   - **Direct edges (`reverse_graph`):**
     - `import a.b.c` → adds `a.b.c` (NOT `a` or `a.b`, unless `strict_init_ancestors=True` or `barrel_map[ancestor].has_side_effects`).
     - `from a.b import X`:
       - If `a.b` is a package in `barrel_map`: resolve `(a.b, X)` via `resolve_barrel_target(...)`:
         - If resolved to concrete module `target_mod` (e.g., `stagerail.composition`): add `target_mod` to `reverse_graph` (and do NOT subscribe consumer to `a.b` unless `strict_init_ancestors=True` or `barrel_map[a.b].has_side_effects`).
         - If unresolved (locally defined in `a/b/__init__.py`, or `X == "*"`, or unknown): add `a.b` to `reverse_graph`.
       - Else (regular module `a/b.py`): add `a.b` (and `a.b.X` if `a.b.X` is a known submodule).
   - **Ancestor-prefix edges (`ancestor_graph`):**
     - Independently record `ancestor_graph[ancestor_pkg].add(consumer_path)` for all proper ancestor packages of every imported module.
     - During BFS seeding, if a changed `.py` file in `changed_files` IS an `__init__.py` (directly modified or deleted in `git diff`), enqueue its package module AND immediately dispatch `ancestor_graph[pkg_mod]`! This guarantees 100% soundness when an `__init__.py` itself is edited, while preventing transitive submodule edits (`cli/validate.py -> cli/serve.py -> stagerail/__init__.py`) from triggering whole-repo fan-out!
     - Also, if `barrel_map[pkg_mod].has_side_effects` is `True` (or `strict_init_ancestors=True`), include `ancestor_graph[pkg_mod]` edges in `reverse_graph[pkg_mod]`.
   - **Barrel re-export transitive isolation:** When `pkg/cli/main.py` changes and `pkg/__init__.py` merely re-exports `from pkg.cli import main` (no side effects, not directly edited in `changed_files`), `pkg/__init__.py` MUST NOT be enqueued as the monolithic `"pkg"` node that fans out to unrelated `from pkg import *` / `import pkg` consumers — UNLESS `pkg/__init__.py` has `has_side_effects=True` or `strict_init_ancestors=True` or a consumer explicitly imported `pkg` via `import pkg` / `from pkg import *`. Wait: if a test literally writes `import pkg; pkg.main()` (without `from pkg import main`), then `reverse_graph["pkg"]` DOES contain that test, and enqueuing `"pkg"` reaches it (correct!), while `tests/unit/orchestration/test_engine.py` (`from pkg.orchestration.engine import Engine`) is NOT in `reverse_graph["pkg"]` (because of ancestor pruning), and `tests/unit/test_container.py` (`from pkg import build_container`) is in `reverse_graph["pkg.composition"]` (NOT `reverse_graph["pkg"]`, because of barrel resolution)! That means `pkg/__init__.py` can still be enqueued cleanly for genuine `import pkg` / `from pkg import *` consumers with ZERO false negatives AND ZERO false fan-out!
3. **Barrel-aware DI adapters (zero adapter changes required):** When `build_analysis_context()` builds `ModuleInfo.symbol_imports` for each module, it resolves any `from pkg import Sym` target through `barrel_map` via `resolve_barrel_target()`. That way, if `pkg/ports/__init__.py` re-exports `UserRepo` from `pkg/ports/repo.py`, `ModuleInfo.symbol_imports["UserRepo"]` maps directly to `"pkg.ports.repo.UserRepo"`, so all built-in and third-party DI adapters (`SubtypeAdapter`, `FastAPIAdapter`, `DependencyInjectorAdapter`, `InjectorPunqAdapter`, etc.) automatically emit edges against `"pkg.ports.repo"` with zero false negatives.
4. **Test-file filtering (`affected_tests`):**
   - In `_register_test_file(path, test_root)`:
     - Always enqueue `_test_module_names(path, resolved_worktree, test_root)` into BFS so shared helpers (`fakes/*.py`, `support.py`, `helpers.py`) propagate to all importing tests.
     - Only add `path` to `affected_tests` if `path.is_file()` AND `is_test_file(path, resolved_worktree, test_file_globs)` is `True`!
   - Also apply `is_test_file` in `config.resolve_extra_deps()` when expanding directory or wildcard `extra_deps` targets (while still honoring an explicit single-file target if named directly).

### 3.4 `di/diagnostics.py` — Unmatched `sync_config_globs` Diagnostic

New module: `src/pytest_ast_impact/di/diagnostics.py`:
- `find_unmatched_sync_configs(changed_files: frozenset[Path], worktree_root: Path, di_cfg: DIConfig, generated_bindings: GeneratedBindings | None, extra_deps: Mapping[str, tuple[str, ...]]) -> tuple[str, ...]`:
  - Returns empty `()` if `not di_cfg.enabled` or `not di_cfg.sync_config_globs`.
  - For each changed file (sorted by worktree-relative POSIX path):
    - Skip if it does not match any glob in `di_cfg.sync_config_globs`.
    - Skip if it matches any key glob in `generated_bindings.file_deps` (when `generated_bindings` is provided) OR any key glob in `extra_deps`.
    - Otherwise add `rel_posix` to unmatched list.
- `format_unmatched_sync_config_notes(unmatched: Sequence[str]) -> list[str]`:
  - Returns `[f"sync_config_globs matched {p} but 0 DI bindings referenced it — consider extra_deps if static tests should run" for p in unmatched]`.

### 3.5 `plugin.py` — Wiring, `--impact-explain`, and `--impact-report`

- Pass `strict_init_ancestors=plugin_cfg.strict_init_ancestors` and `test_file_globs=plugin_cfg.test_file_globs` into `analyze_impact_graph()`.
- Compute `unmatched_sync_configs = find_unmatched_sync_configs(...)` in `build_impact_plan()` and store on `ImpactPlan.unmatched_sync_configs`.
- In `pytest_terminal_summary` (`--impact-explain`): if `plan.unmatched_sync_configs` is non-empty, print a `diagnostics:` section listing each formatted note.
- In `serialize_report(plan)` (`--impact-report` JSON): always include top-level `"unmatched_sync_configs": list(plan.unmatched_sync_configs)` (an empty list `[]` when none, keeping all existing v0.1/v0.2 keys unchanged).
- Bump package version to `0.3.0` in `pyproject.toml` and `src/pytest_ast_impact/__init__.py`.

---

## 4. Acceptance Criteria

1. **Barrel + Ancestor Pruning (Stagerail Regression Scenario):** In a modular monolith where `src/pkg/__init__.py` re-exports `main` (from `pkg.cli.main`) and `build_container` (from `pkg.composition.container`), editing `src/pkg/cli/validate.py` (imported by `pkg.cli.main`) selects `tests/cli/test_cli.py` and a test importing `from pkg import main`, while **ignoring** `tests/core/test_container.py` (`from pkg import build_container`) and `tests/orchestration/test_engine.py` (`from pkg.orchestration.engine import Engine`).
2. **Direct `__init__.py` Edit Soundness:** Directly editing `src/pkg/core/__init__.py` still selects tests importing `from pkg.core import a` and `from pkg.core import other`.
3. **Side-Effect `__init__.py` Soundness:** When `src/pkg/__init__.py` contains top-level executable side effects (e.g., `register_all()`), editing a module imported by `src/pkg/__init__.py` still propagates to `pkg.*` consumers.
4. **`strict_init_ancestors = true` Opt-In:** Setting `strict_init_ancestors = true` restores v0.2.0 unconditional parent-package prefix propagation.
5. **Multi-Hop Barrel Re-Export & Barrel DI Recall:** `pkg/__init__.py` re-exporting from `pkg/sub/__init__.py` which re-exports from `pkg/sub/impl.py` resolves `from pkg import Thing` cleanly to `pkg.sub.impl` (handling re-export cycles without infinite recursion), and a `SubtypeAdapter` subclass importing an interface through a barrel `__init__.py` still propagates to tests importing that interface through the barrel.
6. **Non-Test Helper Filtering & Propagation:** Editing `src/pkg/auth.py` imported by `tests/fakes/auth_fake.py` imported by `tests/web/test_login.py` selects ONLY `tests/web/test_login.py` in `selected_test_files` (excluding `tests/fakes/auth_fake.py`), while editing `tests/fakes/auth_fake.py` directly still selects `tests/web/test_login.py`.
7. **Unmatched `sync_config_globs` Diagnostic:** Editing `config/app.yaml` (matching `di.sync_config_globs`) with 0 matching DI bindings and 0 `extra_deps` emits the diagnostic note in `--impact-explain` and records `"config/app.yaml"` in `--impact-report`'s `unmatched_sync_configs`.
8. **Zero Regression:** All existing tests pass (updating `tests/test_graph.py::test_relative_imports_in_module_and_init` to verify the new pruned default AND `strict_init_ancestors=True`), `ruff check .` (including Bandit `S`), `ruff format --check .`, strict `mypy`, and `coverage report --fail-under=90` pass.
