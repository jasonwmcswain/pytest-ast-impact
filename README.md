# `pytest-ast-impact`

[![CI](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/ci.yml/badge.svg)](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/ci.yml)
[![Publish to PyPI](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/publish.yml/badge.svg)](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/publish.yml)
[![PyPI version](https://img.shields.io/pypi/v/pytest-ast-impact)](https://pypi.org/project/pytest-ast-impact/)
[![Python Versions](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)](https://pypi.org/project/pytest-ast-impact/)
[![Pytest Compatibility](https://img.shields.io/badge/pytest-%3E%3D7.0-blue)](https://docs.pytest.org/)
[![License](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)

<!-- METRICS-BADGES:START -->
[![Coverage](https://img.shields.io/badge/coverage-90.3%25-brightgreen)](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/ci.yml)
[![Pass Rate](https://img.shields.io/badge/pass%20rate-100%25-brightgreen)](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/tests-86%20passed-brightgreen)](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/ci.yml)
<!-- METRICS-BADGES:END -->
[![Type Check](https://img.shields.io/badge/mypy-strict-blue)](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/ci.yml)
[![Code Style & Security](https://img.shields.io/badge/ruff-lint%20%2B%20bandit-261230?logo=ruff)](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/ci.yml)
[![Typing](https://img.shields.io/badge/typing-PEP%20561-blue)](src/pytest_ast_impact/py.typed)
[![Runtime Dependencies](https://img.shields.io/badge/runtime%20deps-pytest%20only-brightgreen)](pyproject.toml)

Stateless, worktree-safe AST-based Regression Test Selection (RTS) plugin for `pytest`.

Built for large Python modular monoliths (10,000+ tests) and concurrent agent workflows running in isolated `git worktree` environments — zero coverage baseline, zero `.testmondata` database, and pre-import filtering via `pytest_ignore_collect`.

## Why `pytest-ast-impact`?

- **Zero baseline / zero state:** Computes impacted test files directly from `git diff` and static Python AST analysis inside the active worktree.
- **Worktree-safe:** Uses `git merge-base HEAD <base_ref>` plus staged, unstaged, and untracked changes so upstream commits landing on `main` after branching never pollute your worktree's test selection.
- **Fast collection:** Filters unaffected test modules in `pytest_ignore_collect` so pytest never parses or imports them.
- **Fail-safe defaults:** Automatically falls back to collecting the full test suite (`full_fallback`) when `conftest.py`, `pyproject.toml`, lockfiles, configured `fallback_globs`, or Git metadata errors occur.
- **Deterministic & auditable:** Includes concise pytest header summaries, `--impact-explain`, and machine-readable `--impact-report` JSON output.

## Safety & Verification Guarantees

Every push and pull request is verified in [GitHub Actions CI](https://github.com/jasonwmcswain/pytest-ast-impact/actions/workflows/ci.yml):

- **Enforced coverage floor (`>=90%`):** Measured via `coverage.py` with live badges automatically updated on `main`.
- **Cross-version matrix:** Tested against Python `3.11`, `3.12`, and `3.13` as well as `pytest 7.x` and latest `pytest`.
- **Static & security checks:** Strict `mypy` type checking (`strict = true`), PEP 561 `py.typed` marker, `ruff` formatting/linting, and `flake8-bandit` (`S`) security rules.
- **Zero extra runtime dependencies:** Uses Python's standard library and `pytest>=7.0` only — minimal supply-chain surface.
- **Fail-safe selection contract:** Any Git error, missing `base_ref`, invalid configuration, or global invalidator triggers `full_fallback` rather than silently skipping tests.

## Installation

Requires Python `>=3.11` and `pytest>=7.0` (zero additional runtime dependencies).

```bash
pip install pytest-ast-impact
```

Or for local development:

```bash
pip install -e .
```

The plugin registers itself automatically via the `pytest11` entry point (`ast_impact = "pytest_ast_impact.plugin"`).

## Quickstart

```bash
# Run only tests impacted by changes in the active git worktree (vs origin/main)
pytest --impacted-only

# Override the base ref (e.g. local branch or release branch)
pytest --impacted-only --impact-base-ref=main

# Preview selected tests with explanation without running them
pytest --impacted-only --collect-only --impact-explain

# Emit a JSON impact report
pytest --impacted-only --impact-report=artifacts/impact.json
```

## CLI Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--impacted-only` | `False` | Enable stateless AST-based test filtering. |
| `--impact-base-ref` | `origin/main` (or `pyproject.toml` `base_ref`) | Git ref used to compute `git merge-base HEAD <ref>`. |
| `--impact-report` | `None` | Write a JSON summary of changed files, selected tests, and fallback reasons. |
| `--impact-explain` | `False` | Print a terminal summary of changed files, selected tests, and fallback reasons. |

## Configuration (`pyproject.toml`)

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

[tool.pytest_ast_impact.di]
enabled = true
adapters = ["auto"]
extra_ignored_bases = []
container_modules = []
max_fanout_warn = 50
bindings_file = ".ast-impact-bindings.toml"
sync_config_globs = [
    "config/**/*.toml",
    "config/**/*.json",
    "config/**/*.yaml",
    "config/**/*.yml",
    "config/**/*.ini",
]
sync_scanners = ["string_refs", "entry_points", "config_files"]
```

When `--impacted-only` intentionally filters out all test files (e.g., a docs-only edit), `empty_exit_zero = true` converts pytest's exit code `5` (`NO_TESTS_COLLECTED`) to `0` (`OK`). Set `empty_exit_zero = false` to preserve native exit code `5`.

## Dependency Injection (DI) Support

`pytest-ast-impact` understands indirect dependency wiring through a **two-layer, purely static architecture** (zero runtime imports of user code):

1. **Layer 1 — Pluggable AST DI Adapters** (enabled by default with `adapters = ["auto"]`):
   - `subtype`: links concrete subclasses (`class PostgresRepo(UserRepo)`) back to their base/interface modules (ignoring common stdlib/framework bases like `abc.ABC`, `typing.Protocol`, `pydantic.BaseModel`).
   - `fastapi`: tracks `Depends(...)`, `Security(...)`, and `app.dependency_overrides[orig] = override`.
   - `dependency_injector`: tracks `providers.Factory/Singleton/...` registrations and `container.wire(...)`.
   - `injector_punq`: tracks `binder.bind(...)`, `@provider`, and `container.register(...)` (including `container_modules` overrides).
   - `pytest_plugins`: tracks `pytest_plugins = [...]` declarations in `conftest.py` and test files.
   - **Third-party adapters:** Register custom adapters via the `pytest_ast_impact.di_adapters` Python entry-point group.

2. **Layer 2 — Static Binding Sync (`pytest-ast-impact-sync` & `.ast-impact-bindings.toml`)**:
   For dynamic string-based imports (`importlib.import_module(...)`, `pkgutil`, `entry_points`, or YAML/JSON/TOML/INI config files referencing Python modules), run the included static sync CLI to generate a deterministic `.ast-impact-bindings.toml` file:

   ```bash
   # Generate or update .ast-impact-bindings.toml
   pytest-ast-impact-sync

   # Preview changes and inspect discovered bindings without writing
   pytest-ast-impact-sync --dry-run --explain

   # Verify bindings are up to date in CI (exits 1 if stale or missing)
   pytest-ast-impact-sync --check
   ```

   You can also enforce freshness automatically via `pre-commit` using the bundled `.pre-commit-hooks.yaml`:

   ```yaml
   repos:
     - repo: https://github.com/jasonwmcswain/pytest-ast-impact
       rev: v0.2.0
       hooks:
         - id: pytest-ast-impact-sync
   ```

Set `[tool.pytest_ast_impact.di] enabled = false` to disable both Layer 1 adapters and Layer 2 `.ast-impact-bindings.toml` loading (restoring pure import-graph v0.1.0 behavior). Any malformed bindings file, unknown adapter name, or adapter failure safely triggers `full_fallback` with a pytest warning.

## Documentation

- **Core Design Specification:** [docs/superpowers/specs/2026-12-28-pytest-ast-impact-design.md](docs/superpowers/specs/2026-12-28-pytest-ast-impact-design.md)
- **DI Adapter Architecture Specification:** [docs/superpowers/specs/2026-12-28-di-adapter-architecture-design.md](docs/superpowers/specs/2026-12-28-di-adapter-architecture-design.md)
- **Phased Roadmap:** [docs/ROADMAP.md](docs/ROADMAP.md)
- **Implementation Plan:** [docs/superpowers/plans/2026-12-28-pytest-ast-impact.md](docs/superpowers/plans/2026-12-28-pytest-ast-impact.md)

## License

Apache License 2.0 — see [LICENSE](LICENSE).
