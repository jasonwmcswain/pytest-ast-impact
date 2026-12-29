# Design Specification: `pytest-ast-impact`

**Date:** 2026-12-28
**Status:** Approved for v0.1.0 implementation
**Package:** `pytest-ast-impact` (`pytest11` entry point)
**License:** Apache-2.0
**Python Compatibility:** `>=3.11`
**Runtime Dependencies:** `pytest>=7.0` (standard library only otherwise)

---

## 1. Intent & Context

Large Python modular monoliths (10,000+ tests across `core`, `web`, `cli`, and `integration` suites) often have multiple autonomous agents or engineers working concurrently in isolated `git worktree` checkouts. Coverage-based Regression Test Selection (RTS) tools such as `pytest-testmon` require a costly baseline coverage run (15–40% slower than plain pytest) and maintain a stateful SQLite database (`.testmondata`) that causes write contention, cold-start penalties, and cross-branch cache drift across parallel worktrees.

`pytest-ast-impact` solves this by providing **stateless, worktree-isolated Regression Test Selection** as a native `pytest` plugin:

- Computes changed files directly from Git (`git merge-base` + working tree + untracked files) in the active worktree.
- Builds a static Python AST reverse-dependency graph on the fly with zero persistent state and zero baseline test runs.
- Filters unaffected test modules before pytest parses or imports them via `pytest_ignore_collect`.
- Fails safe to running the full test suite whenever global configuration, fixtures, or Git resolution cannot guarantee soundness.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Zero baseline / zero state:** No database, no cache synchronization, and zero cold-start test runs per worktree.
2. **Worktree isolation:** Diff against `git merge-base HEAD <base_ref>` plus local uncommitted/untracked changes so upstream commits landing on `main` after branching do not pollute an agent's selection.
3. **Pre-import collection filtering:** Skip unaffected test files in `pytest_ignore_collect` so pytest does not parse or import thousands of unrelated modules.
4. **Sound fail-safe defaults:** Fall back to full-suite collection (`full_fallback`) whenever global invalidators (`conftest.py`, `pyproject.toml`, lockfiles), configured `fallback_globs`, or Git errors occur.
5. **Deterministic and auditable output:** Provide a concise report header, `--impact-explain` terminal breakdown, and machine-readable `--impact-report` JSON output.
6. **Zero extra runtime dependencies:** Rely exclusively on Python 3.11+ stdlib (`ast`, `tomllib`, `subprocess`, `dataclasses`, `pathlib`, `json`) and `pytest>=7.0`.

### Non-Goals (v0.1.0)
- **Dynamic runtime tracing:** Does not trace `importlib.import_module()`, string-based plugin registries, or runtime dependency injection.
- **Automatic non-Python dependency parsing:** Does not parse SQL, Jinja, YAML, or JSON files automatically (supported via explicit `extra_deps` and `fallback_globs`).
- **Cross-language RTS:** Scoped strictly to Python and `pytest`.

### Anti-Goals
- **Silent false negatives on broken Git state:** Never skip tests if Git fails, `base_ref` is missing, or `merge-base` has no common ancestor.
- **Breaking directory traversal:** Never ignore directories or `conftest.py` files in `pytest_ignore_collect`.
- **Silent CI breakage on no-op diffs:** Do not fail agent/CI loops with pytest exit code `5` (`NO_TESTS_COLLECTED`) when filtering intentionally selects 0 tests (unless explicitly opted out).

---

## 3. Approaches Evaluated

| Approach | Summary | Tradeoffs | Decision |
| :--- | :--- | :--- | :--- |
| **A. Native `pytest11` plugin with `pytest_ignore_collect` + stdlib AST** | Standalone package registered via `pytest11`; computes `ImpactPlan` once in `pytest_configure` and filters `.py` files in `pytest_ignore_collect`. | Avoids importing skipped tests (huge speedup at 10k tests), zero external deps, clean `pytester` testing, reusable across repos. | **Selected** |
| **B. `pytest_collection_modifyitems` filtering** | Let pytest import and collect all 10,000 tests, then deselect unaffected items afterward. | Simpler hook, but still pays full import/collection time for all 10k tests — unacceptable at scale. | Rejected |
| **C. Coverage-based index (`.testmondata` / `.tia/map.json`)** | Record dynamic coverage per test and query diffs against a persisted index. | Catches dynamic imports, but requires expensive cold-start baselines and conflicts across concurrent git worktrees. | Rejected for local/agent RTS (recommended only as a complementary CI merge gate) |

---

## 4. Architecture & Package Layout

```text
pytest-ast-impact/
├── pyproject.toml
├── README.md
├── LICENSE
├── docs/
│   ├── ROADMAP.md
│   └── superpowers/
│       ├── specs/2026-12-28-pytest-ast-impact-design.md
│       └── plans/2026-12-28-pytest-ast-impact.md
├── src/
│   └── pytest_ast_impact/
│       ├── __init__.py       # Public exports and package version
│       ├── config.py         # PluginConfig, ImpactPlan, TOML loading, glob matching
│       ├── git_diff.py       # Worktree root, merge-base + working/untracked diff, GitDiffError
│       ├── graph.py          # AST import extraction, reverse adjacency map, transitive BFS
│       └── plugin.py         # pytest11 hooks, CLI options, header/explain/JSON reporting
└── tests/
    ├── test_config.py        # TOML loading, defaults, glob matching, invalidation rules
    ├── test_git_diff.py      # Temp git repos, worktree isolation, deleted/untracked/errors
    ├── test_graph.py         # Absolute/relative imports, submod imports, cycles, test helpers
    └── test_plugin.py        # End-to-end hook verification via pytest's `pytester` fixture
```

### Entry Point (`pyproject.toml`)

```toml
[project]
name = "pytest-ast-impact"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["pytest>=7.0"]

[project.entry-points.pytest11]
ast_impact = "pytest_ast_impact.plugin"
```

---

## 5. Public Interface

### 5.1 CLI Options

| Flag | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `--impacted-only` | bool flag | `False` | Enable stateless AST-based test filtering. |
| `--impact-base-ref` | string | `None` (falls back to config `base_ref`, then `"origin/main"`) | Git ref used to compute `git merge-base HEAD <ref>`. |
| `--impact-report` | path | `None` | Write a JSON summary report to the specified file path. |
| `--impact-explain` | bool flag | `False` | Print a concise terminal breakdown of changed files, selected test files, and fallback reasons. |

### 5.2 Configuration (`pyproject.toml`)

Configuration is loaded from `[tool.pytest_ast_impact]` in `<worktree_root>/pyproject.toml`. CLI flags take highest precedence over `pyproject.toml`, which takes precedence over built-in defaults.

```toml
[tool.pytest_ast_impact]
base_ref = "origin/main"
src_roots = ["src"]
test_roots = ["tests"]
empty_exit_zero = true
global_invalidators = [
    "pyproject.toml",
    "poetry.lock",
    "uv.lock",
    "conftest.py",
]
fallback_globs = [
    "migrations/**",
    "src/**/settings.py",
]

[tool.pytest_ast_impact.extra_deps]
"src/my_app/web/templates/**" = ["tests/web/**"]
```

#### Config Key Semantics
- `src_roots: tuple[str, ...]` — Default `("src",)`. Relative directories (from worktree root) containing application source packages.
- `test_roots: tuple[str, ...]` — Default `("tests",)`. Relative directories containing test suites and test helpers.
- `base_ref: str` — Default `"origin/main"`. Overridden by `--impact-base-ref`.
- `empty_exit_zero: bool` — Default `True` *(design call)*. When `--impacted-only` is active in `filtered` mode and selects 0 test files, converts pytest exit code `5` (`NO_TESTS_COLLECTED`) to `0` (`OK`). Set `false` to preserve pytest's native exit code `5`.
- `global_invalidators: tuple[str, ...]` — Default `("pyproject.toml", "poetry.lock", "uv.lock", "conftest.py")`. Entries without `/` or glob wildcards match any changed file with that basename anywhere in the repo; entries containing `/` or wildcards match against worktree-relative POSIX paths.
- `fallback_globs: tuple[str, ...]` — Default `()`. Glob patterns (supporting `**` recursive matching) matched against worktree-relative POSIX paths; any match triggers `full_fallback`.
- `extra_deps: dict[str, tuple[str, ...]]` — Default `{}`. Maps changed-file glob patterns to one or more test path/glob patterns. When a changed file matches a key glob, all existing `.py` files matching any value glob under the worktree are added to `selected_test_files`.

---

## 6. Component Contracts

### 6.1 `config.py` — Data Models, TOML Loading, and Glob Matching

```python
SelectionMode = Literal["disabled", "filtered", "full_fallback"]


@dataclass(frozen=True)
class PluginConfig:
    base_ref: str = "origin/main"
    src_roots: tuple[str, ...] = ("src",)
    test_roots: tuple[str, ...] = ("tests",)
    global_invalidators: tuple[str, ...] = (
        "pyproject.toml",
        "poetry.lock",
        "uv.lock",
        "conftest.py",
    )
    fallback_globs: tuple[str, ...] = ()
    extra_deps: dict[str, tuple[str, ...]] = field(default_factory=dict)
    empty_exit_zero: bool = True


@dataclass(frozen=True)
class ImpactPlan:
    mode: SelectionMode
    base_ref: str
    worktree_root: Path | None = None
    changed_files: frozenset[Path] = field(default_factory=frozenset)
    selected_test_files: frozenset[Path] | None = None
    fallback_reason: str | None = None
    analysis_ms: int = 0
```

- `load_config(worktree_root: Path) -> PluginConfig`: Reads `worktree_root / "pyproject.toml"` with `tomllib` if present; parses `[tool.pytest_ast_impact]`. Malformed TOML raises a clear error or triggers `full_fallback` during plugin configuration (handled safely in `plugin.py`).
- `match_glob(rel_posix: str, pattern: str) -> bool`: Deterministic recursive glob matcher compatible with Python 3.11+ where `**` matches zero or more path segments (`src/**/settings.py` matches both `src/settings.py` and `src/a/b/settings.py`; `migrations/**` matches any file under `migrations/`).
- `find_fallback_reason(changed_files: frozenset[Path], worktree_root: Path, cfg: PluginConfig) -> str | None`: Checks `global_invalidators` first, then `fallback_globs`, returning a concise human-readable reason (e.g., `"global invalidator modified: tests/conftest.py"` or `"fallback glob 'migrations/**' matched: migrations/001.sql"`).
- `resolve_extra_deps(changed_files: frozenset[Path], worktree_root: Path, cfg: PluginConfig) -> set[Path]`: Evaluates `extra_deps` rules against all changed files and returns matching existing resolved `.py` test paths.

### 6.2 `git_diff.py` — Worktree-Safe Change Detection

- `class GitDiffError(RuntimeError)`: Raised when `git` is unavailable, `cwd` is not a Git repository, or `git merge-base HEAD <base_ref>` fails.
- `get_worktree_root(cwd: Path | None = None) -> Path`: Runs `git rev-parse --show-toplevel` and returns `Path(stdout.strip()).resolve()`.
- `get_changed_files(base_ref: str = "origin/main", cwd: Path | None = None) -> tuple[Path, frozenset[Path]]`:
  1. Resolves `worktree_root = get_worktree_root(cwd)`.
  2. Runs `git merge-base HEAD <base_ref>` to compute `merge_base`. If this fails (missing ref, detached history with no common ancestor), raises `GitDiffError`.
  3. Collects null-delimited (`-z`) relative file paths from three sources:
     - Branch commits since merge base: `git diff --name-only -z <merge_base>...HEAD`
     - Staged and unstaged working-tree edits: `git diff --name-only -z HEAD`
     - Untracked non-ignored files: `git ls-files --others --exclude-standard -z`
  4. Normalizes every path to `(worktree_root / rel_path).resolve(strict=False)`.
  5. **Retains deleted files** (even though `not path.exists()`) and **retains non-Python files** so `global_invalidators`, `fallback_globs`, `extra_deps`, and deleted-module triggers all work accurately.

### 6.3 `graph.py` — Static AST Reverse-Dependency Graph

- `path_to_module(path: Path, root: Path) -> str`:
  - Converts `<root>/pkg/core/auth.py` → `"pkg.core.auth"`.
  - Converts `<root>/pkg/core/__init__.py` → `"pkg.core"`.
  - Converts `<root>/__init__.py` → `""`.
- `extract_imports(file_path: Path, current_module: str | None = None, is_package: bool = False) -> set[str]`:
  - Parses `file_path` via `ast.parse`. On `SyntaxError`, `UnicodeDecodeError`, or `OSError`, logs a warning and returns `set()` without crashing.
  - `ast.Import`: For each `alias.name`, adds `alias.name` and all parent package prefixes (`a.b.c` → `a.b.c`, `a.b`, `a`).
  - `ast.ImportFrom`:
    - Resolves `node.level == 0` (absolute) directly from `node.module`.
    - Resolves `node.level > 0` (relative) against `current_module` (if `is_package`, base package is `current_module`; otherwise parent of `current_module`; pops `node.level - 1` segments; ignores invalid over-relative imports gracefully).
    - Records the resolved module, all its parent package prefixes, AND for every `alias` where `alias.name != "*"`, records `f"{resolved}.{alias.name}"` (handles `from pkg.core import auth` where `auth` is a submodule, as well as `from .. import core`).
- `build_reverse_dependency_graph(worktree_root: Path, src_roots: Sequence[Path], test_roots: Sequence[Path]) -> dict[str, set[Path]]`:
  - Walks all `.py` files under existing `src_roots` and `test_roots`.
  - Computes each file's module name (for relative import resolution inside both `src_roots` and `test_roots`) and indexes every extracted import key → `{resolved_file_path}`.
- `find_affected_test_files(changed_files: frozenset[Path], worktree_root: Path, src_roots: Sequence[Path], test_roots: Sequence[Path]) -> frozenset[Path]`:
  - Seeds BFS queue from:
    - Modified or deleted `.py` files under `src_roots` → mapped via `path_to_module(f, src_root)`.
    - Modified or deleted `.py` files under `test_roots` → if existing, directly added to `affected_tests`; also enqueues its module name(s) (both relative to `worktree_root` and relative to `test_root`) so editing a shared test helper (e.g., `tests/helpers.py`) propagates to test files that import it *(design call)*.
  - Performs BFS with a `visited: set[str]` guard (preventing infinite loops on circular imports).
  - For each consumer path reached:
    - If under `src_roots`: enqueue its module name if unvisited.
    - If under `test_roots`: add consumer path to `affected_tests` (if existing), and also enqueue its test-module names if unvisited so transitive test helpers propagate.
  - Returns `frozenset[Path]` of existing resolved test files.

### 6.4 `plugin.py` — Pytest Hooks & Reporting

| Hook | Behavior |
| :--- | :--- |
| `pytest_addoption(parser)` | Adds group `"ast-impact"` with `--impacted-only`, `--impact-base-ref`, `--impact-report`, `--impact-explain`. |
| `pytest_configure(config)` | If `--impacted-only` is `False`, stores `ImpactPlan(mode="disabled", base_ref=...)` and exits immediately. Otherwise measures elapsed wall time (`time.perf_counter()`), loads `PluginConfig`, computes `get_changed_files()`, checks fallback rules, resolves `extra_deps`, runs AST BFS, and stores `ImpactPlan` on `config._ast_impact_plan`. On `GitDiffError` or malformed `pyproject.toml`, records `mode="full_fallback"` with explicit `fallback_reason` and emits a `pytest` warning. |
| `pytest_ignore_collect(collection_path, config)` | Returns `False` when `plan.mode != "filtered"`, when `collection_path.is_dir()`, or when `collection_path.name == "conftest.py"`. For `.py` files, returns `collection_path.resolve() not in plan.selected_test_files`. |
| `pytest_report_header(config)` | When `plan.mode == "filtered"`: returns `f"ast-impact: filtered ({len(selected)} test files from {len(changed)} changed files, base={plan.base_ref}, {plan.analysis_ms}ms)"`. When `plan.mode == "full_fallback"`: returns `f"ast-impact: full_fallback (reason: {plan.fallback_reason}, base={plan.base_ref})"`. |
| `pytest_terminal_summary(terminalreporter, exitstatus, config)` | When `--impact-explain` is set and `plan.mode != "disabled"`, writes a dedicated `ast-impact explanation` section showing mode, base ref, fallback reason (if any), changed files (relative to worktree), and selected test files (relative to worktree). |
| `pytest_sessionfinish(session, exitstatus)` | 1. If `plan.mode == "filtered"`, `not plan.selected_test_files`, `exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED`, and `cfg.empty_exit_zero` is `True`, sets `session.exitstatus = pytest.ExitCode.OK`. 2. If `--impact-report` is set and `plan.mode != "disabled"`, writes the JSON report (creating parent dirs as needed). |

### 6.5 JSON Report Schema (`--impact-report`)

```json
{
  "mode": "filtered",
  "base_ref": "origin/main",
  "worktree_root": "/path/to/worktree-a",
  "fallback_reason": null,
  "changed_files": [
    "src/my_app/core/auth.py"
  ],
  "selected_test_files": [
    "tests/core/test_auth.py",
    "tests/web/test_login.py"
  ],
  "stats": {
    "changed_count": 1,
    "selected_file_count": 2,
    "analysis_ms": 412
  }
}
```

- Paths in `changed_files` and `selected_test_files` are sorted POSIX strings relative to `worktree_root` (falling back to full POSIX path if outside `worktree_root`).
- In `full_fallback` mode, `selected_test_files` is `null` and `selected_file_count` is `null`.

---

## 7. Design Calls Made Beyond Draft Spec

1. **Zero-impact exit code override (`empty_exit_zero = true`):** Converts exit code `5` → `0` when `--impacted-only` intentionally filters out all test files so agent/CI loops succeed on no-op diffs (configurable off via `empty_exit_zero = false`).
2. **Submodule `from pkg import submod` + test-helper propagation:** Indexes `f"{resolved}.{alias.name}"` for `ImportFrom` aliases and propagates through helper `.py` modules under `test_roots` so shared test factories/utilities are not silent false negatives.
3. **Null-delimited (`-z`) Git output:** Prevents breakage on filenames containing spaces or non-ASCII characters.
4. **Scoped `conftest.py` deferred to v0.2.0:** v0.1.0 faithfully keeps `conftest.py` in `global_invalidators` per the draft spec; directory-scoped `conftest.py` invalidation is scheduled for v0.2.0 on the roadmap.

---

## 8. Acceptance Criteria

All 8 criteria from the specification must be verified by automated unit and `pytester` integration tests:

1. **Direct & transitive selection:** Modifying `src/pkg/core/a.py` imported by `src/pkg/web/b.py` selects `tests/web/test_b.py` and ignores unrelated `tests/cli/test_c.py`.
2. **Relative import resolution:** `from ..core import a` resolves identically to `from pkg.core import a`.
3. **Circular import safety:** Two modules mutually importing each other terminate cleanly during BFS.
4. **Worktree isolation:** Committing a change on `main` after a worktree branches does not cause the worktree's `--impacted-only` run to select tests for the upstream commit.
5. **Uncommitted & untracked files:** Both unstaged edits and newly created untracked `.py` test files are selected.
6. **Global invalidator fallback:** Editing `conftest.py` or `pyproject.toml` sets `mode="full_fallback"` and runs the entire suite.
7. **Zero-change short-circuit:** When no Python files (and no `extra_deps` / `fallback_globs`) changed, pytest collects 0 test files and exits cleanly (`0` with default `empty_exit_zero=true`, or `5` when `empty_exit_zero=false`).
8. **Directory traversal integrity:** `pytest_ignore_collect` never ignores directories or `conftest.py` files.
