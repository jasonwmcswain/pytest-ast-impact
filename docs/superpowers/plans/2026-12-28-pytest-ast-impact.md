# `pytest-ast-impact` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `pytest-ast-impact` v0.1.0, a stateless, worktree-safe `pytest11` plugin that selects impacted test files via `git merge-base` and static Python AST reverse-dependency analysis using `pytest_ignore_collect`.

**Architecture:** Four focused modules under `src/pytest_ast_impact/` — `config.py` (TOML config, `ImpactPlan`, recursive glob matching, invalidators, `extra_deps`), `git_diff.py` (worktree root and null-delimited git diff/untracked/deleted detection), `graph.py` (AST import extraction with absolute/relative/submodule resolution and cycle-safe reverse BFS), and `plugin.py` (`pytest11` hooks, CLI flags, header/explain/JSON report, and `empty_exit_zero` handling).

**Tech Stack:** Python >= 3.11 (stdlib `ast`, `tomllib`, `subprocess`, `dataclasses`, `pathlib`, `json`, `re`), `pytest>=7.0`, `pytester`, `ruff`, `mypy`.

**Spec:** `docs/superpowers/specs/2026-12-28-pytest-ast-impact-design.md`

## Global Constraints

- `requires-python = ">=3.11"` and runtime dependency `pytest>=7.0` only (zero third-party runtime dependencies).
- Entry point `[project.entry-points.pytest11]` with `ast_impact = "pytest_ast_impact.plugin"`.
- Apache-2.0 license matching existing `LICENSE`.
- Stateless execution: never create or mutate cache/database files during test selection (only write `--impact-report` if explicitly requested).
- Fail-safe by default: Git failures, missing `base_ref`, malformed `pyproject.toml`, `global_invalidators`, or `fallback_globs` must fall back to `mode="full_fallback"`.
- `pytest_ignore_collect` must never return `True` for directories or `conftest.py`.
- Zero-impact `filtered` runs convert `ExitCode.NO_TESTS_COLLECTED` (5) to `ExitCode.OK` (0) when `empty_exit_zero = True` (default), and preserve `5` when `empty_exit_zero = False`.

## Review Focus

1. **Deleted `.py` source module imported by a test:** Deleting `src/pkg/core/a.py` retains the deleted path in `changed_files` and still selects `tests/core/test_a.py` so broken imports fail loudly rather than being skipped.
2. **Filenames with spaces or special characters in `git diff`:** Null-delimited (`-z`) git output ensures paths with spaces resolve cleanly without git octal/quote mangling.
3. **Malformed `pyproject.toml`, missing `git`, or missing `base_ref`:** Must never crash `pytest_configure`; must gracefully fall back to `mode="full_fallback"` with a clear `fallback_reason` and pytest warning.
4. **SyntaxError or invalid UTF-8 in an unrelated `.py` file:** `extract_imports` must log a warning and return an empty set rather than aborting graph construction.
5. **Relative imports inside `__init__.py` vs. regular modules & `from pkg import submod`:** `from . import sibling` inside `pkg/__init__.py` resolves to `pkg.sibling`, and `from pkg.core import a` selects tests importing `a` without over-selecting tests that only import `pkg.core.other`.

---

## File Structure

- `pyproject.toml` — Package metadata, `pytest11` entry point, `pytest`/`ruff`/`mypy` configuration.
- `src/pytest_ast_impact/__init__.py` — Exports `__version__`, `ImpactPlan`, `PluginConfig`, `SelectionMode`.
- `src/pytest_ast_impact/config.py` — `PluginConfig`, `ImpactPlan`, `ConfigError`, `load_config`, `match_glob`, `find_fallback_reason`, `resolve_extra_deps`.
- `src/pytest_ast_impact/git_diff.py` — `GitDiffError`, `get_worktree_root`, `get_changed_files`.
- `src/pytest_ast_impact/graph.py` — `path_to_module`, `extract_imports`, `build_reverse_dependency_graph`, `find_affected_test_files`.
- `src/pytest_ast_impact/plugin.py` — `pytest_addoption`, `pytest_configure`, `pytest_ignore_collect`, `pytest_report_header`, `pytest_terminal_summary`, `pytest_sessionfinish`, JSON report serializer.
- `tests/test_config.py` — Unit tests for `config.py`.
- `tests/test_git_diff.py` — Unit/integration tests with real temp git repos & worktrees for `git_diff.py`.
- `tests/test_graph.py` — Unit tests for `graph.py`.
- `tests/test_plugin.py` — End-to-end `pytester` tests verifying all 8 acceptance criteria + CLI/report/explain/error fallbacks.
- `README.md` — Updated usage documentation, CLI flags, `pyproject.toml` example, and link to `docs/ROADMAP.md`.

---

### Task 1: Package Scaffolding & `config.py`

**Files:**
- Create: `pyproject.toml`
- Create: `src/pytest_ast_impact/__init__.py`
- Create: `src/pytest_ast_impact/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  - `SelectionMode = Literal["disabled", "filtered", "full_fallback"]`
  - `PluginConfig` frozen dataclass with fields: `base_ref`, `src_roots`, `test_roots`, `global_invalidators`, `fallback_globs`, `extra_deps`, `empty_exit_zero`
  - `ImpactPlan` frozen dataclass with fields: `mode`, `base_ref`, `worktree_root`, `changed_files`, `selected_test_files`, `fallback_reason`, `analysis_ms`
  - `ConfigError(ValueError)`
  - `load_config(worktree_root: Path) -> PluginConfig`
  - `match_glob(rel_posix: str, pattern: str) -> bool`
  - `find_fallback_reason(changed_files: frozenset[Path], worktree_root: Path, cfg: PluginConfig) -> str | None`
  - `resolve_extra_deps(changed_files: frozenset[Path], worktree_root: Path, cfg: PluginConfig) -> set[Path]`

- [ ] **Step 1: Create `pyproject.toml` and minimal `src/pytest_ast_impact/__init__.py`, install editable package / verify pytest discovers tests**
- [ ] **Step 2: Write failing tests in `tests/test_config.py`** covering defaults when `pyproject.toml` is absent, full `[tool.pytest_ast_impact]` parsing, `ConfigError` on invalid TOML or invalid field types, `match_glob` (`**` zero-or-more segments, `*`, `?`), `find_fallback_reason` (basename `conftest.py`, path/glob invalidators, `fallback_globs`), and `resolve_extra_deps`.
- [ ] **Step 3: Run `pytest tests/test_config.py -v` and verify RED**
- [ ] **Step 4: Implement `src/pytest_ast_impact/config.py` and export public types in `src/pytest_ast_impact/__init__.py`**
- [ ] **Step 5: Run `pytest tests/test_config.py -v` and verify GREEN**
- [ ] **Step 6: Commit** `feat: scaffold package and implement config and glob matching`

---

### Task 2: Worktree-Safe Git Change Detection (`git_diff.py`)

**Files:**
- Create: `src/pytest_ast_impact/git_diff.py`
- Test: `tests/test_git_diff.py`

**Interfaces:**
- Produces:
  - `GitDiffError(RuntimeError)`
  - `get_worktree_root(cwd: Path | None = None) -> Path`
  - `get_changed_files(base_ref: str = "origin/main", cwd: Path | None = None) -> tuple[Path, frozenset[Path]]`

- [ ] **Step 1: Write failing tests in `tests/test_git_diff.py`** using real temporary `git init` repos and `git worktree add` covering:
  - `get_worktree_root` inside a worktree and nested subdirectory
  - Committed branch delta isolated from later commits on `main` (Acceptance Criterion 4)
  - Staged, unstaged, and untracked files (Acceptance Criterion 5)
  - Deleted files retained in returned `frozenset[Path]` (Review Focus 1)
  - Filenames containing spaces (Review Focus 2)
  - Non-Python files (e.g., `pyproject.toml`, `migrations/001.sql`) retained
  - `GitDiffError` when outside a git repo or when `base_ref` does not exist / has no common ancestor (Review Focus 3)
- [ ] **Step 2: Run `pytest tests/test_git_diff.py -v` and verify RED**
- [ ] **Step 3: Implement `src/pytest_ast_impact/git_diff.py`** using `subprocess.run(..., capture_output=True, check=False)` and `-z` null-delimited git output.
- [ ] **Step 4: Run `pytest tests/test_git_diff.py -v` and verify GREEN**
- [ ] **Step 5: Commit** `feat: implement worktree-safe git diff detection`

---

### Task 3: Static AST Reverse-Dependency Graph (`graph.py`)

**Files:**
- Create: `src/pytest_ast_impact/graph.py`
- Test: `tests/test_graph.py`

**Interfaces:**
- Produces:
  - `path_to_module(path: Path, root: Path) -> str`
  - `extract_imports(file_path: Path, current_module: str | None = None, is_package: bool = False) -> set[str]`
  - `build_reverse_dependency_graph(worktree_root: Path, src_roots: Sequence[Path], test_roots: Sequence[Path]) -> dict[str, set[Path]]`
  - `find_affected_test_files(changed_files: frozenset[Path], worktree_root: Path, src_roots: Sequence[Path], test_roots: Sequence[Path]) -> frozenset[Path]`

- [ ] **Step 1: Write failing tests in `tests/test_graph.py`** covering:
  - `path_to_module` for regular modules, `__init__.py`, and root `__init__.py`
  - Direct and multi-hop transitive selection (`a.py` -> `b.py` -> `test_b.py`, ignoring `test_c.py`) (Acceptance Criterion 1)
  - `from pkg.core import a` selecting `test_a.py` without over-selecting `test_other.py`, while editing `pkg/core/__init__.py` selects both (Review Focus 5)
  - Relative imports (`from ..core import a`, `from . import sibling` in both regular module and `__init__.py`, over-relative import safety) (Acceptance Criterion 2, Review Focus 5)
  - Circular imports terminating cleanly during BFS (Acceptance Criterion 3)
  - Deleted source file still selecting dependent tests (Review Focus 1)
  - Shared test helper under `tests/` propagating to tests importing it
  - `SyntaxError` and invalid UTF-8 bytes handled with warning, no crash (Review Focus 4)
- [ ] **Step 2: Run `pytest tests/test_graph.py -v` and verify RED**
- [ ] **Step 3: Implement `src/pytest_ast_impact/graph.py`**
- [ ] **Step 4: Run `pytest tests/test_graph.py -v` and verify GREEN**
- [ ] **Step 5: Commit** `feat: implement static AST reverse-dependency graph`

---

### Task 4: Pytest Plugin Hooks, CLI Flags, and Reporting (`plugin.py`)

**Files:**
- Create: `src/pytest_ast_impact/plugin.py`
- Test: `tests/test_plugin.py`

**Interfaces:**
- Consumes:
  - `config.py`: `PluginConfig`, `ImpactPlan`, `ConfigError`, `load_config`, `find_fallback_reason`, `resolve_extra_deps`
  - `git_diff.py`: `GitDiffError`, `get_changed_files`
  - `graph.py`: `find_affected_test_files`
- Produces:
  - `pytest_addoption(parser)`
  - `pytest_configure(config)`
  - `pytest_ignore_collect(collection_path, config)`
  - `pytest_report_header(config)`
  - `pytest_terminal_summary(terminalreporter, exitstatus, config)`
  - `pytest_sessionfinish(session, exitstatus)`
  - `build_impact_plan(cwd: Path, base_ref_override: str | None = None) -> tuple[ImpactPlan, PluginConfig]`
  - `serialize_report(plan: ImpactPlan) -> dict[str, Any]`

- [ ] **Step 1: Write failing end-to-end `pytester` tests in `tests/test_plugin.py`** covering:
  - Plugin disabled by default (normal pytest runs all tests without touching git)
  - Direct & transitive selection via `--impacted-only --impact-base-ref=main` (AC 1)
  - Relative import end-to-end selection (AC 2)
  - Circular import end-to-end selection (AC 3)
  - Git worktree isolation from newer commits on `main` (AC 4)
  - Uncommitted edits and newly created untracked test files (AC 5)
  - Global invalidator (`conftest.py`, `pyproject.toml`) and `fallback_globs` triggering `full_fallback` (AC 6)
  - Zero-change short-circuit collecting 0 tests with exit code `0` by default and exit code `5` when `empty_exit_zero = false` (AC 7)
  - Directory traversal integrity: nested tests run and `conftest.py` fixtures still load when filtered (AC 8)
  - `extra_deps` non-Python template change selecting mapped tests
  - Deleted `.py` module still selecting affected test file (Review Focus 1)
  - Missing `base_ref` and malformed `pyproject.toml` falling back safely to `full_fallback` with warning (Review Focus 3)
  - `--impact-report` JSON schema validation (filtered and `full_fallback`)
  - `--impact-explain` terminal output
  - Pre-import proof: unaffected test file with module-level `raise RuntimeError("should not import")` is never imported by `pytest_ignore_collect`!
- [ ] **Step 2: Run `pytest tests/test_plugin.py -v` and verify RED**
- [ ] **Step 3: Implement `src/pytest_ast_impact/plugin.py`**
- [ ] **Step 4: Run `pytest tests/test_plugin.py -v` and verify GREEN**
- [ ] **Step 5: Commit** `feat: implement pytest11 hooks, explain output, and JSON report`

---

### Task 5: Documentation, Full Verification, and Whole-Branch Review

**Files:**
- Modify: `README.md`
- Modify: `docs/ROADMAP.md` (check off completed v0.1.0 items)

- [ ] **Step 1: Update `README.md`** with installation, quickstart, CLI flags, `pyproject.toml` configuration reference, and link to design spec & roadmap.
- [ ] **Step 2: Update `docs/ROADMAP.md`** to mark v0.1.0 deliverables complete.
- [ ] **Step 3: Run full test suite (`pytest -v`), `ruff check .`, `ruff format --check .`, and `mypy src tests`**
- [ ] **Step 4: Commit documentation updates** `docs: update README and v0.1.0 roadmap status`
- [ ] **Step 5: Dispatch a fresh code review subagent (`research` / `self`) over the entire branch diff** to inspect against the spec and Review Focus; address any Critical/Important findings with TDD before finalizing.
