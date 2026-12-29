# Design Specification: Pluggable Dependency Injection (DI) Support & Automated Binding Sync

**Date:** 2026-12-28
**Status:** Approved
**Target Release:** `pytest-ast-impact` v0.2.0
**Depends On:** [v0.1.0 Core Design Specification](2026-12-28-pytest-ast-impact-design.md)
**Runtime Dependencies:** `pytest>=7.0` + Python 3.11+ standard library only (zero new runtime dependencies)

---

## 1. Intent & Context

In v0.1.0, [`graph.py`](file:///home/antigravity/jasonwmcswain/pytest-ast-impact/src/pytest_ast_impact/graph.py) builds its reverse-dependency graph solely from static Python `import` / `from ... import` statements (plus `conftest.py` fixture-subtree propagation). That works cleanly for direct imports, but **Dependency Injection (DI)** intentionally decouples consumers from concrete implementations:

- A web endpoint or test imports only an abstraction (`UserRepository` `Protocol`/`ABC`, or a `FastAPI` `Depends(get_repo)` factory), while the concrete implementation (`PostgresUserRepository`) is wired in a separate container module or registered via `binder.bind(UserRepository, PostgresUserRepository)`.
- Dynamic or config-driven DI resolves implementations from string paths (`importlib.import_module("app.repos.postgres")`), `pyproject.toml` `[project.entry-points]`, or YAML/JSON/TOML config files.

In both cases, editing `postgres_user_repo.py` may not have a reverse `import` path to the tests that exercise it through the abstraction — causing false negatives (missed regressions). At the same time, forcing developers to manually maintain `extra_deps` mappings in `pyproject.toml` creates ongoing upkeep burden and drift.

This design introduces a **two-layer, pluggable DI architecture**:

1. **Layer 1 — Live Pluggable AST DI Adapters:** Run automatically during `pytest --impacted-only` with zero generated files and zero baseline state, adding DI-aware edges (`impl -> interface`, container wiring, framework registrations, `pytest_plugins`) into the reverse-dependency graph.
2. **Layer 2 — Automated Binding Sync CLI (`pytest-ast-impact-sync`):** Eliminates manual upkeep for dynamic, string-based, and config-driven DI by statically scanning the repository and maintaining a deterministic, committed `.ast-impact-bindings.toml` file via CI (`--check` on PRs, auto-commit on `main`) or pre-commit.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Preserve stateless, zero-baseline worktree safety:** Layer 1 runs in-memory on the active worktree's ASTs; Layer 2 produces a small, deterministic, version-controlled TOML file that works identically across parallel `git worktree` agents with zero lock contention.
2. **Pluggable adapter architecture:** Ship built-in adapters for the most common Python DI patterns while allowing repos and third-party packages to register custom adapters via standard Python `entry_points` (`pytest_ast_impact.di_adapters`).
3. **Eliminate manual `extra_deps` upkeep:** Automatically discover string-referenced modules, `entry_points`, and config-file bindings via `pytest-ast-impact-sync`, with `--check` mode for CI/pre-commit drift detection.
4. **Prevent fan-out explosions:** Guard against overly broad base classes (`object`, `ABC`, `Protocol`, `BaseModel`, `Exception`) or high-fanout interfaces accidentally selecting the entire 10,000-test suite.
5. **Auditable selection:** Surface DI-derived edges in `--impact-explain` and `--impact-report` so humans and agents can see *which* adapter or generated binding caused a test file to be selected.
6. **Zero new runtime dependencies:** Rely strictly on Python 3.11+ stdlib (`ast`, `tomllib`, `json`, `configparser`, `re`, `importlib.metadata`).

### Non-Goals
- **Runtime execution / container instantiation:** Neither Layer 1 nor Layer 2 imports or executes application code, instantiates DI containers, or runs FastAPI/Django startup hooks.
- **Full whole-program type inference (mypy/pyright):** Layer 1 uses lightweight AST symbol resolution (local imports + class/call expressions), not a full static type checker.
- **Replacing coverage-based CI merge gates:** Arbitrary runtime metaprogramming (e.g., constructing module names via `f"app.{env}_repo"` from external environment variables) remains best covered by full-suite merge-queue CI.

### Anti-Goals
- **Breaking v0.1.0 performance:** DI AST analysis must reuse the already-parsed `ast.AST` trees from `build_reverse_dependency_graph()` — never re-read or re-parse files per adapter.
- **Silent adapter crashes:** A buggy custom/third-party adapter must never silently drop tests; adapter failures trigger `full_fallback` with a warning (consistent with v0.1.0 fail-safe semantics).
- **Clobbering user config:** `pytest-ast-impact-sync` must never overwrite hand-written settings in `pyproject.toml`.

---

## 3. Approaches Evaluated

| Approach | Summary | Tradeoffs | Decision |
| :--- | :--- | :--- | :--- |
| **A. Two-Layer Pluggable AST Adapters + Automated Binding Sync CLI** | Live AST adapters in `graph.py` for Python DI patterns + `pytest-ast-impact-sync` CLI for string/config/entry-point bindings saved in `.ast-impact-bindings.toml`. | Stateless & fast in worktrees, covers all major Python DI styles, zero manual upkeep, extensible via `entry_points`, zero new deps. | **Selected** |
| **B. Live AST Adapters Only (No Sync CLI)** | Only analyze Python AST at pytest runtime. | Misses YAML/JSON/TOML config-driven DI and forces manual `extra_deps` upkeep for string-loaded plugins. | Rejected (leaves manual upkeep) |
| **C. Runtime Container Introspection** | Import and inspect the app's DI container at `pytest_configure` time. | Executes app code during collection, breaks if DB/env vars are missing, violates pre-import speed goal. | Rejected |

---

## 4. Architecture Overview

```text
                        ┌────────────────────────────────────┐
                        │  git_diff.py (changed_files)       │
                        └─────────────────┬──────────────────┘
                                          │
          ┌───────────────────────────────┴───────────────────────────────┐
          ▼                                                               ▼
┌────────────────────────────────────┐              ┌─────────────────────────────────────────┐
│ Layer 1: Live AST Analysis         │              │ Layer 2: Generated Bindings             │
│ (Single-pass AST parse per .py)    │              │ (.ast-impact-bindings.toml)             │
│                                    │              │                                         │
│ 1. Import edges (v0.1.0)           │              │ Maintained automatically by:            │
│ 2. Pluggable DIAdapter registry:   │              │   pytest-ast-impact-sync [--check]      │
│    - subtype (ABC/Protocol/class)  │              │                                         │
│    - fastapi (Depends/overrides)   │              │ Built-in sync scanners:                 │
│    - dependency_injector           │              │   - string_refs (importlib / "a.b:C")   │
│    - injector_punq (bind/register) │              │   - entry_points (pyproject.toml)       │
│    - pytest_plugins                │              │   - config_files (TOML/JSON/YAML/INI)   │
│    - custom entry_points adapters  │              │                                         │
└─────────────────┬──────────────────┘              └────────────────────┬────────────────────┘
                  │                                                      │
                  └──────────────────────────┬───────────────────────────┘
                                             ▼
                        ┌────────────────────────────────────┐
                        │ Unified Reverse-Dependency Graph   │
                        │ & Cycle-Safe BFS (graph.py)        │
                        └─────────────────┬──────────────────┘
                                          ▼
                        ┌────────────────────────────────────┐
                        │ ImpactPlan + pytest_ignore_collect │
                        │ + --impact-explain / --impact-report│
                        └────────────────────────────────────┘
```

### Package Layout Additions

```text
src/pytest_ast_impact/
├── __init__.py          # Export DIAdapter, DIEdge, ModuleInfo, AnalysisContext
├── config.py            # Add DIConfig, generated bindings loader
├── graph.py             # Single-pass AST index + pluggable DI edge integration
├── plugin.py            # Surface DI provenance in explain/report output
└── di/
    ├── __init__.py      # Adapter registry & entry_points discovery
    ├── base.py          # DIAdapter Protocol, ModuleInfo, DIEdge, AnalysisContext
    ├── adapters.py      # Built-in Layer 1 AST adapters (subtype, fastapi, dependency_injector, injector_punq, pytest_plugins)
    ├── scanners.py      # Built-in Layer 2 sync scanners (string_refs, entry_points, config_files)
    └── sync.py          # CLI (`pytest-ast-impact-sync`) & deterministic TOML serializer
```

---

## 5. Layer 1: Pluggable AST Adapter Contract

### 5.1 Core Data Types (`di/base.py`)

```python
from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

EdgeKind = Literal[
    "import",
    "subtype",
    "di_binding",
    "di_override",
    "pytest_plugin",
    "generated_binding",
]

@dataclass(frozen=True)
class ModuleInfo:
    """Single-pass parsed representation of a Python module in the worktree."""
    path: Path                        # Resolved absolute path
    module_name: str                  # Dotted module name (e.g. "app.core.auth")
    is_package: bool                  # True for __init__.py
    is_test: bool                     # True if classified under test_roots
    tree: ast.AST                     # Parsed AST (shared across all adapters)
    symbol_imports: Mapping[str, str] # Local name -> resolved dotted target (e.g. {"UserRepo": "app.core.ports.UserRepo"})

@dataclass(frozen=True)
class DIEdge:
    """Directed propagation edge: if `provider` changes, propagate impact to `consumer`."""
    provider: str                     # Dotted module name (e.g. "app.repos.postgres")
    consumer: str | Path              # Dotted module name OR resolved Path (e.g. test file / directory)
    kind: EdgeKind
    adapter: str                      # Adapter name (e.g. "subtype", "fastapi")
    detail: str = ""                  # Human-readable reason for --impact-explain

@dataclass(frozen=True)
class AnalysisContext:
    """Read-only repository index passed to every DIAdapter."""
    worktree_root: Path
    src_roots: tuple[Path, ...]
    test_roots: tuple[Path, ...]
    modules: Mapping[str, ModuleInfo]          # module_name -> ModuleInfo
    modules_by_path: Mapping[Path, ModuleInfo] # resolved path -> ModuleInfo
    known_src_modules: frozenset[str]          # All dotted module names under src_roots
    ignored_bases: frozenset[str]              # Excluded base classes/modules for subtype adapter
    container_modules: tuple[str, ...] = ()    # Worktree-relative globs for generic container calls

class DIAdapter(Protocol):
    """Protocol implemented by built-in and third-party DI adapters."""
    name: str

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        """Inspect `ctx.modules` and yield additional reverse-dependency edges."""
        ...
```

### 5.2 Shared Symbol Resolution (`ModuleInfo.symbol_imports`)

During the single AST parse of each file, `graph.py` builds a lightweight `symbol_imports: dict[str, str]` mapping each locally imported alias to its resolved dotted path:

- `import app.repos.pg as pg` → `"pg": "app.repos.pg"`
- `from app.core.ports import UserRepo as Repo` → `"Repo": "app.core.ports.UserRepo"`
- `from ..core.ports import UserRepo` → `"UserRepo": "app.core.ports.UserRepo"`

When an adapter resolves a dotted target like `"app.core.ports.UserRepo"`, it maps that symbol to its owning module via longest-prefix match against `ctx.known_src_modules` (e.g. `"app.core.ports"`). This avoids needing a full type checker while accurately resolving module-level wiring across files.

### 5.3 Built-In Layer 1 Adapters (`di/adapters.py`)

All built-in adapters are pure AST consumers of `AnalysisContext` (no disk I/O, no re-parsing):

| Adapter Name | Patterns Detected | Edges Emitted (`provider -> consumer`) | Safeguards |
| :--- | :--- | :--- | :--- |
| **`subtype`** | `class Impl(Base):` where `Base` resolves to a known module in `ctx.known_src_modules` (covers `ABC`, `Protocol` explicit subclassing, interface inheritance). | `impl_module -> base_module` (if `Impl` changes, tests/consumers importing `Base` are impacted). | Ignores stdlib/third-party/configured `ignored_bases` (exact dotted class path `pkg.mod.Cls`, module prefix `pkg.mod`, or bare class name `Cls`) and any base class whose owning module is outside `src_roots`. |
| **`fastapi`** | 1. `app.dependency_overrides[orig] = override` (Subscript assignment).<br>2. `Depends(provider)` / `Security(provider)` calls (including `Annotated[T, Depends(provider)]`). | 1. `override_module -> orig_module` AND `orig_module -> file_with_override`.<br>2. `provider_module -> declaring_module` (reinforces transitive wiring even when passed via re-exports). | Only matches when `Depends`/`Security` is imported from `fastapi` (or name matches `Depends`/`Security`). |
| **`dependency_injector`** | `providers.Factory(Target, ...)`, `providers.Singleton(Target, ...)`, `providers.Callable(Target, ...)`, `providers.Resource(Target, ...)`, `providers.Object(Target)` inside container classes; `Provide[Container.attr]` in consumer modules. | `target_module -> container_module` and `container_module -> consumer_module` (already partly covered by imports, plus links `provider` targets to `Provide[...]` consumers when containers are wired dynamically via `container.wire(modules=[...])`). | Recognizes `container.wire(modules=[...], packages=[...])` to link container module → wired target modules. |
| **`injector_punq`** | `binder.bind(Interface, to=Impl)` / `binder.multibind(...)` (`injector`), `container.register(Interface, Impl)` / `container.register(Interface, factory=fn)` (`punq`) across all `src_roots`; plus generic 2-arg `provide(Interface, Impl)` / `register_singleton(Interface, Impl)` calls inside files matching `ctx.container_modules`. | `impl_module -> interface_module` (changing `Impl` propagates to any consumer/test importing `Interface`). | Only emits edge when both `Interface` and `Impl` resolve to `ctx.known_src_modules`; generic `provide`/`register_singleton` only run in `container_modules`. |
| **`pytest_plugins`** | Module-level `pytest_plugins = ["pkg.fixtures.db", ...]` or `pytest_plugins = "pkg.fixtures.db"` in `conftest.py` or test files. | `plugin_module -> declaring_file` (and if declared in a `conftest.py`, propagates to the `conftest.py`'s entire test subtree via existing subtree logic). | Handles string literal, list, and tuple assignments. |

### 5.4 Adapter Discovery & Registration (`di/__init__.py`)

1. Built-in adapters are registered in a deterministic map: `{"subtype", "fastapi", "dependency_injector", "injector_punq", "pytest_plugins"}`.
2. Third-party / project-local custom adapters are discovered via `importlib.metadata.entry_points(group="pytest_ast_impact.di_adapters")`:
   - **Loading contract *(design call)*:** An entry point may resolve to either a `DIAdapter` **instance** (exposing callable `extract_edges`) or a zero-argument **class/factory** returning a `DIAdapter` (instantiated via `loaded()` if `callable(loaded)`).
   - **Naming & collisions *(design call)*:** Registered under `ep.name` (logging a warning if `getattr(adapter, "name", ep.name) != ep.name`). A third-party entry point with the same name as a built-in adapter **overrides** the built-in adapter (logged at `INFO` level) so projects can customize built-in behavior.
3. Configuration in `[tool.pytest_ast_impact.di]` controls which adapters are active:
   - Default: `enabled = true`, `adapters = ["auto"]` (runs all built-in + installed entry-point adapters).
   - Explicit list: `adapters = ["subtype", "fastapi"]` (runs only named adapters). An unknown adapter name raises `ConfigError`, triggering `mode="full_fallback"` with a warning *(design call)*.
   - Layer 2 only: `enabled = true`, `adapters = []` (skips Layer 1 adapters while still loading `bindings_file`).
   - Master kill-switch: `enabled = false` disables **both** Layer 1 adapters and Layer 2 `bindings_file`, restoring exact v0.1.0 import-only selection *(design call)*.
4. **Fail-safe error handling:** If loading or executing any adapter raises an exception, `plugin.py` records `mode="full_fallback"` with `fallback_reason="DI adapter '<name>' failed: <error>"` and emits a pytest warning.

---

## 6. Layer 2: Automated Binding Sync (`pytest-ast-impact-sync`)

### 6.1 Purpose & Generated Artifact

Dynamic DI patterns — string-based `importlib.import_module("app.backends.s3")`, `[project.entry-points]`, or YAML/JSON/TOML configuration files — cannot be resolved reliably from Python `import` statements alone without scanning non-Python files.

Instead of asking developers to hand-edit `extra_deps` in `pyproject.toml`, `pytest-ast-impact` provides a standalone CLI entry point:

```toml
[project.scripts]
pytest-ast-impact-sync = "pytest_ast_impact.di.sync:main"
```

Running `pytest-ast-impact-sync` performs deterministic static analysis across the repository and writes `.ast-impact-bindings.toml` at the worktree root:

```toml
# AUTO-GENERATED by `pytest-ast-impact-sync` — DO NOT EDIT MANUALLY.
# Re-run `pytest-ast-impact-sync` to refresh (or `pytest-ast-impact-sync --check` in CI).
schema_version = 1

# Module-to-module bindings discovered from string paths & entry points
# Format: "provider.module" = ["consumer.module", ...]
[module_bindings]
"my_app.repos.postgres" = ["my_app.core.container", "my_app.core.ports"]
"my_app.plugins.billing" = ["my_app.cli.loader"]

# Non-Python file globs to module/test dependencies (merged with pyproject.toml extra_deps)
[file_deps]
"config/services.yaml" = ["my_app.repos.postgres", "my_app.core.container"]
"pyproject.toml" = ["my_app.plugins.billing"]
```

### 6.2 Built-In Layer 2 Scanners (`di/scanners.py`)

| Scanner | What It Scans | Discovery Logic | Output |
| :--- | :--- | :--- | :--- |
| **`string_refs`** | All `.py` files under `src_roots` and `test_roots`. | 1. Direct `importlib.import_module("a.b.c")` and `import_string("a.b.c:Cls")` calls.<br>2. String literals matching `^([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+)(?::[a-zA-Z_]\w*)?$` whose module prefix exists in `ctx.known_src_modules` (validating against real repo modules eliminates false positives from URLs, log messages, or third-party strings). | `module_bindings`: `referenced_module -> containing_module` |
| **`entry_points`** | `pyproject.toml` `[project.entry-points]` tables. | Parses `"pkg.mod:obj"` values; maps each entry-point target module to any module in `src_roots` / `test_roots` that calls `importlib.metadata.entry_points(group="<group>")` (or `entry_points().select(group="<group>")`). | `module_bindings`: `plugin_module -> loader_module` |
| **`config_files`** | Non-Python files matching `sync_config_globs` (default: `("config/**/*.toml", "config/**/*.json", "config/**/*.yaml", "config/**/*.yml", "config/**/*.ini")`, customizable in `pyproject.toml`). | Extracts string values via `tomllib` (`.toml`), `json` (`.json`), `configparser` (`.ini`), and safe regex token scanning (`.yaml`/`.yml` — zero PyYAML dependency required). Any dotted identifier matching `ctx.known_src_modules` links the config file → referenced module (so editing the config file triggers BFS from all modules it references!). | `file_deps`: `config_rel_posix -> [referenced_modules...]` |

### 6.3 How `.ast-impact-bindings.toml` Is Consumed at Runtime

1. During `pytest_configure`, `load_config()` checks for `<worktree_root>/<bindings_file>` (default `.ast-impact-bindings.toml`). If absent, it is silently skipped (zero friction for projects that don't use Layer 2).
2. If present:
   - `[module_bindings]` entries are injected as `DIEdge(provider, consumer, kind="generated_binding", adapter="bindings_file")` into the reverse-dependency graph.
   - `[file_deps]` entries link changed non-Python files directly into the BFS queue (seeding every referenced module in `src_roots` and selecting any referenced test file under `test_roots`).
   - Editing `.ast-impact-bindings.toml` itself is treated as a normal change — or can be added to `global_invalidators` if a team wants binding-file edits to trigger a full run.
3. Hand-written `extra_deps` in `pyproject.toml` remain 100% untouched and are merged with `.ast-impact-bindings.toml` at runtime.

### 6.4 CLI & Automated Upkeep Workflows

```bash
# Regenerate .ast-impact-bindings.toml in place
pytest-ast-impact-sync

# CI / pre-commit drift check (exits 0 if up to date, exits 1 with summary if stale)
pytest-ast-impact-sync --check

# Inspect discovered bindings and their scanner provenance without writing
pytest-ast-impact-sync --dry-run --explain
```

**Automated CI Upkeep (Zero Human Maintenance):**
- **On Pull Requests:** CI runs `pytest-ast-impact-sync --check` (or developers run it automatically via `.pre-commit-hooks.yaml`).
- **On `main` Push:** Optional GitHub Actions step runs `pytest-ast-impact-sync` and auto-commits `.ast-impact-bindings.toml` with `[skip ci]` if changed — identical to the repository's existing `update_readme_badges.py` workflow.

---

## 7. Configuration Schema (`pyproject.toml`)

```toml
[tool.pytest_ast_impact.di]
# Master switch for all DI features — Layer 1 adapters AND Layer 2 bindings_file (default: true)
enabled = true

# Built-in or entry-point adapter names, ["auto"] for all available, or [] for Layer 2 only
adapters = ["auto"]

# Replaces the built-in default ignored_bases list (exact dotted class, module prefix, or bare name)
ignored_bases = [
    "object",
    "abc.ABC",
    "typing.Protocol",
    "typing.Generic",
    "enum.Enum",
    "builtins.Exception",
    "pydantic.BaseModel",
]

# Appended to `ignored_bases` so projects can exclude custom base classes without copy-pasting defaults
extra_ignored_bases = []

# Worktree-relative globs where generic 2-arg `provide(Interface, Impl)` / `register_singleton(...)` calls are matched
container_modules = []

# Warn if a single DI edge fans out to more than N direct consumers (0 = unlimited)
max_fanout_warn = 50

# Path to Layer 2 generated bindings file relative to worktree root (empty string disables Layer 2)
bindings_file = ".ast-impact-bindings.toml"

# Globs scanned by `pytest-ast-impact-sync` config_files scanner
sync_config_globs = [
    "config/**/*.toml",
    "config/**/*.json",
    "config/**/*.yaml",
    "config/**/*.yml",
    "config/**/*.ini",
]

# Scanners enabled for `pytest-ast-impact-sync` (default: all three)
sync_scanners = ["string_refs", "entry_points", "config_files"]
```

---

## 8. Integration with `--impact-explain` & `--impact-report`

- **`--impact-explain`:** Adds a concise summary of active DI adapters and, when DI edges contributed to selection, lists the triggered DI edges (e.g., `di_edges_used: 2 (subtype: app.repos.pg -> app.core.ports; fastapi: app.auth.mock -> app.auth.deps)`).
- **`--impact-report` JSON:** Adds an optional `di` object to the report payload (backward-compatible with v0.1.0 consumers):

```json
{
  "di": {
    "enabled": true,
    "adapters": ["subtype", "fastapi", "dependency_injector", "injector_punq", "pytest_plugins"],
    "bindings_file_loaded": true,
    "edges_indexed": 42,
    "edges_traversed": 3
  }
}
```

---

## 9. Safety, Performance & Fan-Out Guardrails

1. **Single-Pass AST Reuse:** `build_reverse_dependency_graph()` parses every `.py` file once into `ModuleInfo.tree` and passes the read-only `AnalysisContext` to all enabled adapters. Expected overhead on 10,000 tests: `<100ms`.
2. **Cycle Safety:** DI edges (`impl -> interface` and `interface -> impl` via imports) naturally introduce 2-cycles into the reverse graph. The existing `visited: set[str]` BFS guard in `graph.py` guarantees termination in $O(V + E)$ time.
3. **Fan-Out Protection:**
   - The `subtype` adapter only emits edges when the base class resolves to a module inside `src_roots` AND is not listed in `ignored_bases` (so `class Foo(BaseModel)` or `class Bar(Protocol)` never creates edges).
   - If a single DI target fans out to more than `max_fanout_warn` modules, emit a `logger.warning` naming the interface/adapter so teams can tune `ignored_bases` if a base class (e.g., `app.core.BaseEntity`) is too broad.
4. **Malformed Generated Bindings:** If `.ast-impact-bindings.toml` has invalid TOML or unsupported `schema_version`, fall back safely to `mode="full_fallback"` with a clear warning.

---

## 10. What's Left to the Builder

- Exact AST node visitor structure inside each built-in adapter (`ast.walk` vs `ast.NodeVisitor` per `ModuleInfo.tree`).
- Exact helper layout for longest-prefix module resolution from `symbol_imports` and `known_src_modules`.
- Formatting details of `--dry-run --explain` CLI output and `.pre-commit-hooks.yaml` hook definition.

---

## 11. Acceptance Criteria

1. **`subtype` adapter:** Modifying `src/pkg/repos/postgres.py` (`class PostgresRepo(UserRepo)`) selects `tests/services/test_users.py` which only imports `UserRepo` from `src/pkg/core/ports.py`, while ignoring unrelated `tests/cli/test_cli.py`.
2. **`subtype` fan-out guard:** Modifying a class inheriting from `Protocol`, `ABC`, or a configured `ignored_bases` entry does NOT fan out to unrelated subclasses.
3. **`fastapi` adapter:** Modifying an override provider registered via `app.dependency_overrides[get_db] = get_test_db` selects tests importing `get_db` / the router; modifying a `Depends(get_current_user)` target selects affected endpoint tests.
4. **`dependency_injector` adapter:** Modifying a class wired via `providers.Singleton(MyService)` and `container.wire(modules=[...])` selects tests for the wired consumer modules.
5. **`injector_punq` adapter:** Modifying `Impl` bound via `binder.bind(Interface, to=Impl)` or `container.register(Interface, Impl)` selects tests importing `Interface`.
6. **`pytest_plugins` adapter:** Modifying a module referenced in `pytest_plugins = ["pkg.fixtures"]` inside `tests/web/conftest.py` selects tests under `tests/web/`.
7. **Custom third-party adapter:** A custom `DIAdapter` registered via `pytest_ast_impact.di_adapters` entry point is discovered when `adapters = ["auto"]` and adds its edges to BFS; an adapter raising an exception triggers `full_fallback` with a warning.
8. **Automated Binding Sync (`pytest-ast-impact-sync`):**
   - Discovers `importlib.import_module("pkg.plugins.a")`, string path `"pkg.plugins.b:Handler"`, `[project.entry-points]`, and `config/services.yaml` module references.
   - Produces deterministic sorted `.ast-impact-bindings.toml`.
   - `--check` exits `0` when up to date and `1` when stale.
   - Modifying `config/services.yaml` or `src/pkg/plugins/a.py` selects the impacted test file automatically via `.ast-impact-bindings.toml` during `pytest --impacted-only`.
9. **Disable switch & backward compatibility:** Setting `[tool.pytest_ast_impact.di] enabled = false` preserves exact v0.1.0 import-only selection behavior, and all 86 existing v0.1.0 tests remain green.
