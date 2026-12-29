# `pytest-ast-impact` `0.3.0` Precision Improvements — Parallel Implementation Plan

> **For agentic workers:** Executed via `superpowers:dispatching-parallel-agents` in two disjoint-file waves (Wave 1: 3 parallel agents; Wave 2: 2 parallel agents), followed by whole-branch review and verification.

**Goal:** Eliminate barrel `__init__.py` fan-out and parent-package prefix pollution, filter `selected_test_files` to actual test modules (`test_file_globs`), and surface unmatched `sync_config_globs` diagnostics in `--impact-explain` / `--impact-report` for `pytest-ast-impact` `0.3.0`.

**Architecture:** Three independent core modules implemented concurrently in Wave 1 (`barrel.py`, `config.py`, `di/diagnostics.py`), integrated concurrently across disjoint files in Wave 2 (`graph.py` and `plugin.py` + docs + `0.3.0` bump).

**Tech Stack:** Python >= 3.11 (stdlib `ast`, `dataclasses`, `pathlib`, `typing`), `pytest>=7.0`, `pytester`, `ruff` (with Bandit `S`), `mypy --strict`, `coverage.py` (`>=90%`).

**Spec:** `docs/superpowers/specs/2026-12-28-v03-precision-improvements-design.md`

## Global Constraints

- Zero new runtime dependencies beyond `pytest>=7.0` (Python 3.11+ stdlib only).
- Single-pass AST parsing: never re-read or re-parse `.py` files when computing barrel export maps or side-effect checks.
- Soundness on direct `__init__.py` edits and side-effect `__init__.py` files; barrel-aware `ModuleInfo.symbol_imports` so DI adapters never miss barrel-imported interfaces.
- Every parallel agent edits ONLY its assigned files (strictly disjoint write sets per wave).

## Review Focus

1. **DI adapter + barrel re-export recall:** `SubtypeAdapter` / `FastAPIAdapter` referencing an interface imported through a barrel `pkg/ports/__init__.py` must resolve to the concrete owning module `pkg/ports/repo` so tests importing via the barrel are still selected.
2. **Multi-hop & cyclic barrel re-exports:** `pkg/__init__.py -> pkg/sub/__init__.py -> pkg/sub/impl.py` resolves cleanly, and a circular re-export terminates without `RecursionError`.
3. **Direct `__init__.py` edit vs. transitive submodule edit:** Directly modifying `pkg/core/__init__.py` in `git diff` still invalidates `pkg.core.*` consumers, whereas modifying `pkg/cli/validate.py` re-exported by `pkg/__init__.py` does NOT fan out to unrelated `pkg.orchestration.*` tests.
4. **Helper propagation without `selected_test_files` inflation:** `tests/fakes/auth_fake.py` stays in `reverse_graph` (propagating edits to `tests/web/test_login.py`) while being excluded from `selected_test_files`.
5. **Unmatched `sync_config_globs` vs. matched `extra_deps` / `file_deps`:** Diagnostic note fires ONLY when a changed file matches `di.sync_config_globs` AND matches neither `generated_bindings.file_deps` nor `extra_deps` (and `di.enabled` is `True`).

---

## Wave 1 — Parallel Core Modules (3 Disjoint Agents)

### Wave 1A: `barrel.py` (Side-Effect Detection & Package Barrel Resolution)
- **Owns:** `src/pytest_ast_impact/barrel.py`, `tests/test_barrel.py`
- **Produces:**
  - `BarrelExports(package_module: str, has_side_effects: bool, reexports: Mapping[str, str], local_defs: frozenset[str], has_star_import: bool)`
  - `has_init_side_effects(tree: ast.AST) -> bool`
  - `extract_init_exports(tree: ast.AST, package_module: str) -> BarrelExports`
  - `resolve_barrel_target(package_module: str, symbol: str, barrel_map: Mapping[str, BarrelExports], known_src_modules: frozenset[str]) -> str | None`

### Wave 1B: `config.py` (v0.3.0 Config Options, `is_test_file`, `ImpactPlan` Field)
- **Owns:** `src/pytest_ast_impact/config.py`, `tests/test_config.py`
- **Produces:**
  - `DEFAULT_TEST_FILE_GLOBS: tuple[str, ...] = ("test_*.py", "*_test.py")`
  - `PluginConfig.strict_init_ancestors: bool = False`
  - `PluginConfig.test_file_globs: tuple[str, ...] = DEFAULT_TEST_FILE_GLOBS`
  - `ImpactPlan.unmatched_sync_configs: tuple[str, ...] = ()`
  - `is_test_file(path: Path, worktree_root: Path, test_file_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS) -> bool`
  - Updates `resolve_extra_deps()` to filter directory/wildcard expansions using `is_test_file()` (while still honoring explicit single-file targets).

### Wave 1C: `di/diagnostics.py` (Unmatched `sync_config_globs` Diagnostics)
- **Owns:** `src/pytest_ast_impact/di/diagnostics.py`, `tests/test_di_diagnostics.py`
- **Produces:**
  - `find_unmatched_sync_configs(changed_files: frozenset[Path], worktree_root: Path, di_cfg: DIConfig, generated_bindings: GeneratedBindings | None, extra_deps: Mapping[str, tuple[str, ...]]) -> tuple[str, ...]`
  - `format_unmatched_sync_config_notes(unmatched: Sequence[str]) -> list[str]`

---

## Wave 2 — Parallel Integration (2 Disjoint Agents)

### Wave 2A: `graph.py` Integration
- **Owns:** `src/pytest_ast_impact/graph.py`, `tests/test_graph.py`, `tests/test_di_graph.py`
- **Consumes:** Wave 1A (`barrel.py`) and Wave 1B (`config.is_test_file`, `DEFAULT_TEST_FILE_GLOBS`)
- **Updates:**
  - Single-pass `barrel_map` construction during `_build_graph_and_context()`
  - Two-tier `reverse_graph` + `ancestor_graph` (ancestor pruning by default; direct `__init__.py` edits, side-effect `__init__.py`, and `strict_init_ancestors=True` preserve ancestor edges)
  - Barrel-aware `from pkg import Sym` resolution for both `reverse_graph` and `ModuleInfo.symbol_imports` (making all DI adapters barrel-aware automatically!)
  - `analyze_impact_graph(..., strict_init_ancestors: bool = False, test_file_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS)` and `find_affected_test_files(..., strict_init_ancestors: bool = False, test_file_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS)`
  - Filters `affected_tests` via `is_test_file` while preserving BFS helper propagation.

### Wave 2B: `plugin.py`, Version `0.3.0`, Docs, and E2E Tests
- **Owns:** `src/pytest_ast_impact/plugin.py`, `pyproject.toml`, `src/pytest_ast_impact/__init__.py`, `README.md`, `docs/ROADMAP.md`, `tests/test_plugin.py`
- **Consumes:** Wave 1B (`PluginConfig.strict_init_ancestors`, `test_file_globs`, `ImpactPlan.unmatched_sync_configs`), Wave 1C (`di/diagnostics.py`), and Wave 2A's locked `analyze_impact_graph(..., strict_init_ancestors=..., test_file_globs=...)` signature
- **Updates:**
  - Wires `strict_init_ancestors`, `test_file_globs`, and `find_unmatched_sync_configs` in `build_impact_plan()`
  - Prints unmatched sync config diagnostics in `--impact-explain` (`pytest_terminal_summary`)
  - Always emits top-level `"unmatched_sync_configs": list(plan.unmatched_sync_configs)` in `serialize_report()`
  - Bumps version to `0.3.0` in `pyproject.toml` and `src/pytest_ast_impact/__init__.py`
  - Updates `README.md` and `docs/ROADMAP.md`
  - Adds end-to-end `pytester` tests in `tests/test_plugin.py` covering the `stagerail`-style modular monolith barrel regression, helper filtering, direct `__init__.py` edit, side-effect `__init__.py`, `strict_init_ancestors = true`, and unmatched `sync_config_globs` diagnostic.

---

## Wave 3 — Final Verification & Whole-Branch Review

1. Run `ruff format .`, `ruff check .`, `ruff format --check .`, strict `mypy src scripts tests`, `coverage run --source=pytest_ast_impact -m pytest -v`, and `coverage report --show-missing --fail-under=90`.
2. Dispatch a fresh whole-branch reviewer over `main..HEAD` checking all 5 Review Focus items.
3. Fix any Critical/Important findings via TDD, commit, push, open PR, and verify GitHub Actions CI green.
