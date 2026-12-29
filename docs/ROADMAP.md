# Roadmap: `pytest-ast-impact`

This roadmap tracks the evolution of `pytest-ast-impact` from its v0.1.0 stateless MVP to a high-precision, ecosystem-ready Regression Test Selection (RTS) plugin for large Python modular monoliths and multi-agent `git worktree` workflows.

---

## v0.1.0 — Stateless Core Plugin (Completed)

**Theme:** Fast, zero-baseline, worktree-safe AST test selection with sound fail-safe fallbacks.

- [x] Formal architecture specification and roadmap
- [x] Installable `pytest11` package (`pyproject.toml`, Python `>=3.11`, zero extra runtime dependencies beyond `pytest>=7.0`)
- [x] Worktree-safe Git diff engine (`git_diff.py`): `git rev-parse --show-toplevel`, `git merge-base`, staged/unstaged/untracked files, deleted-file retention, `-z` null-delimited parsing, fail-safe `GitDiffError`
- [x] Static AST reverse-dependency graph (`graph.py`): `ast.Import` and absolute/relative `ast.ImportFrom` (including `from pkg import submod`), parent package prefixes, circular import safety, transitive test-helper propagation
- [x] Configuration & invalidation engine (`config.py`): `[tool.pytest_ast_impact]` in `pyproject.toml`, `global_invalidators`, recursive `fallback_globs`, `extra_deps` mappings, `empty_exit_zero`
- [x] Pytest hook integration (`plugin.py`): `--impacted-only`, `--impact-base-ref`, `--impact-report`, `--impact-explain`, `pytest_ignore_collect`, `pytest_report_header`, `pytest_terminal_summary`, `pytest_sessionfinish`
- [x] Full unit + `pytester` integration test suite covering all 8 acceptance criteria, plus `ruff` and `mypy` verification

---

## v0.2.0 — Pluggable DI Adapter Architecture & Static Binding Sync (Current Milestone)

**Theme:** Close indirect Dependency Injection and dynamic-wiring recall gaps while remaining 100% static, stateless, and zero-dependency.

- [x] Two-layer DI architecture specification (`docs/superpowers/specs/2026-12-28-di-adapter-architecture-design.md`)
- [x] Core DI data models & configuration (`DIConfig`, `DIReportSummary`, `GeneratedBindings`, `DIAdapter`, `DIEdge`, `AnalysisContext`)
- [x] Layer 1 built-in pure-AST adapters (`subtype`, `fastapi`, `dependency_injector`, `injector_punq`, `pytest_plugins`) with single-pass AST reuse
- [x] Pluggable adapter registry with `pytest_ast_impact.di_adapters` `entry_points` discovery and fail-safe `DIAdapterError` fallback
- [x] Layer 2 static binding sync CLI (`pytest-ast-impact-sync` with `--check`, `--dry-run`, `--explain`), deterministic `.ast-impact-bindings.toml` (`schema_version = 1`), static scanners (`string_refs`, `entry_points`, `config_files`), and `.pre-commit-hooks.yaml`
- [x] Plugin integration: DI edges in `--impact-explain`, `"di"` summary in `--impact-report` JSON, `[tool.pytest_ast_impact.di] enabled = false` kill switch, and fail-safe fallback on malformed bindings or adapter errors

---

## v0.3.0 — Modular Monolith Ergonomics & Parallel Execution

**Theme:** Reduce unnecessary full-suite fallbacks and support real-world monolith test runners.

- **Directory-scoped `conftest.py` invalidation:** Treat subdirectory `tests/<module>/conftest.py` edits as invalidating only `tests/<module>/**` instead of triggering a full 10k-test fallback, while keeping root `conftest.py` / `tests/conftest.py` as full-suite invalidators.
- **`pytest-xdist` coordination:** Compute `ImpactPlan` once on the xdist controller and serialize the selected file set to workers so `-n auto` runs never re-parse the AST N times or diverge across workers.
- **Flat / non-`src/` & PEP 420 namespace package support:** Auto-detect top-level package layouts when `src/` is absent, and handle implicit namespace packages cleanly.
- **Dependency chain explanations (`--impact-explain` v2):** Print the exact shortest import path explaining *why* each test file was selected (e.g., `src/app/core/auth.py -> src/app/web/views.py -> tests/web/test_login.py`).
- **Explicit `--impact-changed-files` override:** Allow CI or orchestrators to pass an explicit list of changed files (bypassing `git diff` when operating on shallow clones or custom VCS).

---

## v0.4.0 — Precision & Large-Scale Performance

**Theme:** Higher precision on shared core modules and sub-second selection at 50k+ files.

- **Function/symbol-level AST narrowing (opt-in):** Analyze `ast.FunctionDef` / `ast.ClassDef` diff hunks and imported symbol bindings (`from pkg.core.utils import foo`) so editing an unrelated helper inside a large `utils.py` does not trigger tests that only import `bar`.
- **Re-export (`__init__.py` / `__all__`) precision:** Distinguish barrel re-exports in `__init__.py` from runtime side effects to avoid fan-out across unrelated sibling modules.
- **Opt-in mtime/content-hash AST parse cache:** Local per-worktree cache (e.g., `.pytest_cache/v/ast_impact/`) storing per-file parsed imports keyed by `(mtime_ns, size, sha256)` — strictly read-only safe and worktree-local, keeping cold start zero while dropping repeated runs from ~500ms to <50ms.
- **Benchmark harness:** Synthetic 1,000-file / 10,000-test modular monolith benchmark suite tracking analysis latency and collection speedup in CI.

---

## v0.5.0 — Ecosystem, CI & Hybrid RTS

**Theme:** Production packaging, CI integrations, and optional hybrid coverage bridges.

- **PyPI release pipeline:** Automated wheel/sdist builds, `pytest` compatibility matrix (Python 3.11–3.13, pytest 7/8/9), and release notes.
- **CI integration guides & GitHub Actions examples:** Drop-in workflows pairing fast PR/worktree `--impacted-only` runs with full-suite merge queues.
- **Framework adapter packs:** Expanded third-party rule packs for Django (`INSTALLED_APPS`, URLconfs), Celery tasks, and plugin registries.
- **Hybrid coverage bridge (optional `blasttest` / `coverage.py` export):** Allow merging an optional read-only CI coverage map with live worktree AST analysis for teams needing dynamic-import recall without local `.testmondata` mutation.
