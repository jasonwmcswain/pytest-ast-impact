# Pluggable DI Adapter Architecture & Automated Binding Sync Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement a two-layer, pluggable Dependency Injection (DI) architecture for `pytest-ast-impact` v0.2.0 — Layer 1 live AST DI adapters (built-in + `entry_points` extensible) and Layer 2 automated binding sync CLI (`pytest-ast-impact-sync`) maintaining `.ast-impact-bindings.toml`.

**Architecture:** Introduce a `src/pytest_ast_impact/di/` subpackage containing the core protocol/data models (`base.py`), entry-point adapter registry (`__init__.py`), 5 built-in single-pass AST adapters (`adapters.py`), 3 static sync scanners (`scanners.py`), and deterministic TOML sync CLI (`sync.py`). Extend `config.py` with `DIConfig` and `.ast-impact-bindings.toml` loading, extend `graph.py` to build a single-pass `AnalysisContext` and merge DI edges into reverse-BFS with provenance tracking, and surface DI diagnostics in `plugin.py`'s `--impact-explain` and `--impact-report`.

**Tech Stack:** Python >= 3.11 (stdlib `ast`, `tomllib`, `json`, `configparser`, `re`, `importlib.metadata`, `dataclasses`, `pathlib`, `argparse`), `pytest>=7.0`, `pytester`, `ruff` (with `S` Bandit rules), `mypy --strict`, `coverage.py` (`>=90%` floor).

**Spec:** `docs/superpowers/specs/2026-12-28-di-adapter-architecture-design.md`

## Global Constraints

- `requires-python = ">=3.11"` and zero new runtime dependencies beyond `pytest>=7.0` (Python stdlib only — no PyYAML, no pydantic, no third-party DI packages required at runtime).
- Zero-baseline, stateless worktree safety: Layer 1 runs in-memory on the active worktree's single-pass ASTs; Layer 2 writes a deterministic, sorted `.ast-impact-bindings.toml` without touching `pyproject.toml`.
- `[tool.pytest_ast_impact.di] enabled = false` is a master kill-switch disabling both Layer 1 adapters and Layer 2 `.ast-impact-bindings.toml`, restoring exact v0.1.0 import-only selection.
- Fail-safe by default: adapter load/runtime exceptions, unknown adapter names, or malformed/unsupported `.ast-impact-bindings.toml` must trigger `mode="full_fallback"` with a clear warning — never silently skip tests.
- All 86 existing v0.1.0 tests must remain green, `ruff check .` (including Bandit `S`), `ruff format --check .`, `mypy src scripts tests` (`strict = true`), and `coverage report --fail-under=90` must pass.

## Review Focus

1. **Generic/subscripted & attribute base classes (`class Impl(ports.UserRepo[User]):`):** `ast.Subscript` and `ast.Attribute` base expressions must unwrap cleanly and resolve via `ModuleInfo.symbol_imports` without crashing or dropping the edge. *(Pinned in Task 2)*
2. **DI-induced 2-cycles & `max_fanout_warn` threshold:** Mutual `impl -> interface` (DI) and `interface -> impl` (import) edges must terminate in $O(V + E)$ BFS, and exceeding `max_fanout_warn` must log a warning without dropping edges. *(Pinned in Task 4)*
3. **Malformed or unsupported `schema_version` in `.ast-impact-bindings.toml`:** Must raise `ConfigError` and fall back safely to `mode="full_fallback"` with a pytest warning. *(Pinned in Task 1 & Task 6)*
4. **Faulty or misbehaving third-party `pytest_ast_impact.di_adapters` entry point:** An entry point that raises on load/execution or returns an invalid object must trigger `mode="full_fallback"` with `"DI adapter '<name>' failed: ..."` and a warning. *(Pinned in Task 3 & Task 6)*
5. **Noisy strings & malformed non-Python configs in `pytest-ast-impact-sync`:** URLs, version strings (`1.2.3`), and invalid UTF-8 / broken JSON/TOML/YAML files must not produce false-positive bindings or crash sync. *(Pinned in Task 5)*

---

## File Structure

- **Create:** `src/pytest_ast_impact/di/base.py` — `EdgeKind`, `ModuleInfo`, `DIEdge`, `AnalysisContext`, `DIAdapter`, `GeneratedBindings`, `resolve_dotted_to_module`, `unwrap_expr_name`.
- **Create:** `src/pytest_ast_impact/di/adapters.py` — 5 built-in Layer 1 adapters: `SubtypeAdapter`, `FastAPIAdapter`, `DependencyInjectorAdapter`, `InjectorPunqAdapter`, `PytestPluginsAdapter`.
- **Create:** `src/pytest_ast_impact/di/__init__.py` — `BUILTIN_ADAPTERS`, `discover_adapters`, `resolve_active_adapters`, `DIAdapterError`.
- **Create:** `src/pytest_ast_impact/di/scanners.py` — 3 built-in Layer 2 scanners: `scan_string_refs`, `scan_entry_points`, `scan_config_files`, `run_sync_scanners`.
- **Create:** `src/pytest_ast_impact/di/sync.py` — `serialize_bindings_toml`, `sync_bindings`, CLI `main()` for `pytest-ast-impact-sync`.
- **Modify:** `src/pytest_ast_impact/config.py` — Add `DIConfig`, `GeneratedBindings`, parse `[tool.pytest_ast_impact.di]`, `load_generated_bindings(worktree_root, cfg)`, add optional `di_summary` to `ImpactPlan`.
- **Modify:** `src/pytest_ast_impact/graph.py` — Single-pass `build_analysis_context()`, `extract_symbol_imports()`, integrate DI edges + `GeneratedBindings` into `find_affected_test_files()` (returning/exposing traversed DI provenance + fan-out warnings).
- **Modify:** `src/pytest_ast_impact/plugin.py` — Wire `DIConfig` & `GeneratedBindings` in `build_impact_plan()`, catch `DIAdapterError` → `full_fallback`, surface `di` stats in `--impact-explain` and `--impact-report` JSON.
- **Modify:** `src/pytest_ast_impact/__init__.py` — Export `AnalysisContext`, `DIAdapter`, `DIEdge`, `ModuleInfo`.
- **Modify:** `pyproject.toml` — Register `[project.scripts]` `pytest-ast-impact-sync = "pytest_ast_impact.di.sync:main"`.
- **Create:** `.pre-commit-hooks.yaml` — Drop-in `pytest-ast-impact-sync` hook definition.
- **Modify:** `README.md`, `docs/ROADMAP.md` — Document DI support, `pytest-ast-impact-sync`, and update v0.2.0 roadmap items.
- **Tests:** `tests/test_di_base.py`, `tests/test_di_adapters.py`, `tests/test_di_registry.py`, `tests/test_di_graph.py`, `tests/test_di_sync.py`, plus end-to-end `pytester` tests in `tests/test_plugin.py` and config tests in `tests/test_config.py`.

---

### Task 1: `DIConfig`, `GeneratedBindings`, and `di/base.py` Core Models

**Files:**
- Create: `src/pytest_ast_impact/di/base.py`
- Modify: `src/pytest_ast_impact/config.py`
- Modify: `src/pytest_ast_impact/__init__.py`
- Test: `tests/test_config.py`, `tests/test_di_base.py`

**Interfaces:**
- Produces (`di/base.py`):
  - `EdgeKind = Literal["import", "subtype", "di_binding", "di_override", "pytest_plugin", "generated_binding"]`
  - `ModuleInfo(path, module_name, is_package, is_test, tree, symbol_imports)`
  - `DIEdge(provider, consumer, kind, adapter, detail="")`
  - `AnalysisContext(worktree_root, src_roots, test_roots, modules, modules_by_path, known_src_modules, ignored_bases, container_modules=())`
  - `DIAdapter(Protocol)` with `name: str` and `extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]`
  - `GeneratedBindings(module_bindings: dict[str, tuple[str, ...]], file_deps: dict[str, tuple[str, ...]])`
  - `unwrap_expr_name(node: ast.expr) -> str | None`
  - `resolve_symbol_to_module(expr: ast.expr, mod: ModuleInfo, known_src_modules: frozenset[str]) -> tuple[str | None, str | None]` (returns `(resolved_dotted_symbol, owning_src_module)`)
- Produces (`config.py`):
  - `DIConfig(enabled=True, adapters=("auto",), ignored_bases=DEFAULT_IGNORED_BASES, extra_ignored_bases=(), container_modules=(), max_fanout_warn=50, bindings_file=".ast-impact-bindings.toml", sync_config_globs=DEFAULT_SYNC_CONFIG_GLOBS, sync_scanners=("string_refs", "entry_points", "config_files"))` with helper property `effective_ignored_bases -> frozenset[str]`
  - `PluginConfig.di: DIConfig = field(default_factory=DIConfig)`
  - `DIReportSummary(enabled, adapters, bindings_file_loaded, edges_indexed, edges_traversed, traversed_edges)`
  - `ImpactPlan.di: DIReportSummary | None = None`
  - `load_generated_bindings(worktree_root: Path, cfg: DIConfig) -> tuple[GeneratedBindings, bool]` (returns `(bindings, loaded_from_disk)`)

- [ ] **Step 1: Write failing tests in `tests/test_config.py` and `tests/test_di_base.py`**
  - `test_load_config_di_defaults_and_overrides`: default `DIConfig`, custom `[tool.pytest_ast_impact.di]` parsing (`enabled`, `adapters`, `ignored_bases`, `extra_ignored_bases`, `container_modules`, `max_fanout_warn`, `bindings_file`, `sync_config_globs`, `sync_scanners`), `ConfigError` on bad types (`max_fanout_warn = -1`, `adapters = "auto"`).
  - `test_load_generated_bindings_valid_missing_and_invalid`: missing file returns empty + `False`; valid `schema_version = 1` parses `[module_bindings]` and `[file_deps]` + `True`; malformed TOML or `schema_version = 99` raises `ConfigError` (Review Focus #3); `bindings_file = ""` or `enabled = false` returns empty + `False`.
  - `test_resolve_symbol_to_module_handles_subscript_and_attributes`: `ports.UserRepo[User]` and `Repo` alias resolve via `symbol_imports` + longest-prefix match against `known_src_modules`.
- [ ] **Step 2: Run `pytest tests/test_config.py tests/test_di_base.py -v` and verify RED**
- [ ] **Step 3: Implement `src/pytest_ast_impact/di/base.py`, update `src/pytest_ast_impact/config.py`, and export public types in `src/pytest_ast_impact/__init__.py`**
- [ ] **Step 4: Run `pytest tests/test_config.py tests/test_di_base.py -v` and verify GREEN**
- [ ] **Step 5: Commit** `feat(di): add DIConfig, GeneratedBindings, and core DI base models`

---

### Task 2: Built-In Layer 1 AST DI Adapters (`di/adapters.py`)

**Files:**
- Create: `src/pytest_ast_impact/di/adapters.py`
- Test: `tests/test_di_adapters.py`

**Interfaces:**
- Consumes (`di/base.py`): `AnalysisContext`, `DIAdapter`, `DIEdge`, `ModuleInfo`, `resolve_symbol_to_module`, `unwrap_expr_name`
- Consumes (`config.py`): `match_glob`
- Produces (`di/adapters.py`):
  - `SubtypeAdapter` (`name = "subtype"`)
  - `FastAPIAdapter` (`name = "fastapi"`)
  - `DependencyInjectorAdapter` (`name = "dependency_injector"`)
  - `InjectorPunqAdapter` (`name = "injector_punq"`)
  - `PytestPluginsAdapter` (`name = "pytest_plugins"`)

- [ ] **Step 1: Write failing unit tests in `tests/test_di_adapters.py`** covering:
  - `SubtypeAdapter`: `class PostgresRepo(UserRepo)` emits `impl_mod -> ports_mod`; generic/attribute `class PostgresRepo(ports.UserRepo[User])` unwraps and resolves cleanly (Review Focus #1); ignores `Protocol`, `ABC`, `BaseModel`, `object`, and `extra_ignored_bases` (exact class, module prefix, and bare name) (AC 1, AC 2).
  - `FastAPIAdapter`: `app.dependency_overrides[get_db] = get_test_db` emits bidirectional override edges; `Depends(get_current_user)` and `Annotated[User, Security(get_current_user)]` emit `provider_mod -> declaring_mod` (AC 3).
  - `DependencyInjectorAdapter`: `providers.Singleton(MyService)` / `providers.Factory(MyRepo)` + `container.wire(modules=[web_mod], packages=[pkg])` links targets → container and container → wired modules (AC 4).
  - `InjectorPunqAdapter`: `binder.bind(Interface, to=Impl)` / `binder.multibind(...)` and `container.register(Interface, Impl)` emit `impl_mod -> interface_mod`; generic 2-arg `provide(Interface, Impl)` / `register_singleton(Interface, Impl)` matches ONLY in files matching `ctx.container_modules` (AC 5).
  - `PytestPluginsAdapter`: `pytest_plugins = ["pkg.fixtures"]` and `pytest_plugins = "pkg.fixtures"` in `conftest.py` or test file emit `pkg.fixtures -> declaring_path` (AC 6).
- [ ] **Step 2: Run `pytest tests/test_di_adapters.py -v` and verify RED**
- [ ] **Step 3: Implement `src/pytest_ast_impact/di/adapters.py`**
- [ ] **Step 4: Run `pytest tests/test_di_adapters.py -v` and verify GREEN**
- [ ] **Step 5: Commit** `feat(di): implement built-in Layer 1 AST DI adapters`

---

### Task 3: Pluggable Adapter Registry & `entry_points` Discovery (`di/__init__.py`)

**Files:**
- Create: `src/pytest_ast_impact/di/__init__.py`
- Test: `tests/test_di_registry.py`

**Interfaces:**
- Consumes (`di/base.py`): `DIAdapter`, `AnalysisContext`, `DIEdge`
- Consumes (`di/adapters.py`): all 5 built-in adapter classes
- Consumes (`config.py`): `ConfigError`, `DIConfig`
- Produces (`di/__init__.py`):
  - `DIAdapterError(RuntimeError)`
  - `ENTRY_POINT_GROUP = "pytest_ast_impact.di_adapters"`
  - `discover_adapters() -> dict[str, DIAdapter]`
  - `resolve_active_adapters(cfg: DIConfig) -> list[DIAdapter]`
  - `collect_di_edges(ctx: AnalysisContext, adapters: Sequence[DIAdapter]) -> list[DIEdge]`

- [ ] **Step 1: Write failing tests in `tests/test_di_registry.py`** covering:
  - `adapters = ["auto"]` loads all 5 built-in adapters plus mocked `entry_points` (both instance and zero-arg class/factory forms).
  - Third-party entry point with same name as a built-in overrides the built-in adapter; `ep.name != adapter.name` registers under `ep.name` and logs a warning.
  - Explicit `adapters = ["subtype", "fastapi"]` runs only those two; `adapters = []` returns `[]`.
  - Unknown adapter name in `adapters` raises `ConfigError`.
  - Entry point raising during load, returning non-`DIAdapter` object, or raising inside `extract_edges()` raises `DIAdapterError` naming the adapter (AC 7, Review Focus #4).
- [ ] **Step 2: Run `pytest tests/test_di_registry.py -v` and verify RED**
- [ ] **Step 3: Implement `src/pytest_ast_impact/di/__init__.py`**
- [ ] **Step 4: Run `pytest tests/test_di_registry.py -v` and verify GREEN**
- [ ] **Step 5: Commit** `feat(di): add pluggable adapter registry and entry_points discovery`

---

### Task 4: Single-Pass `AnalysisContext` & DI-Aware Graph Traversal (`graph.py`)

**Files:**
- Modify: `src/pytest_ast_impact/graph.py`
- Test: `tests/test_di_graph.py`

**Interfaces:**
- Consumes (`di/base.py`): `AnalysisContext`, `DIEdge`, `GeneratedBindings`, `ModuleInfo`
- Consumes (`di/__init__.py`): `collect_di_edges`, `resolve_active_adapters`
- Consumes (`config.py`): `DIConfig`, `DIReportSummary`, `match_glob`
- Produces (`graph.py`):
  - `extract_symbol_imports(tree: ast.AST, current_module: str | None, is_package: bool) -> dict[str, str]`
  - `build_analysis_context(worktree_root, src_roots, test_roots, di_cfg=None) -> AnalysisContext`
  - `find_affected_test_files(...)` (preserves full backward compatibility with v0.1.0 call signature!) + `analyze_impact_graph(changed_files, worktree_root, src_roots, test_roots, di_cfg=None, generated_bindings=None, bindings_file_loaded=False) -> tuple[frozenset[Path], DIReportSummary | None]`

- [ ] **Step 1: Write failing tests in `tests/test_di_graph.py`** covering:
  - Single-pass AST parsing (each `.py` file parsed once even with all 5 DI adapters enabled).
  - End-to-end graph traversal for `subtype`, `fastapi`, `dependency_injector`, `injector_punq`, and `pytest_plugins` (including `pytest_plugins` inside `tests/web/conftest.py` propagating to all tests under `tests/web/`).
  - 2-cycle termination (`impl -> interface` via `subtype` + `interface -> impl` via import) (Review Focus #2).
  - `max_fanout_warn` logging when a DI target exceeds threshold without dropping edges (Review Focus #2).
  - `GeneratedBindings` `[module_bindings]` and `[file_deps]` seeding BFS when a non-Python config file or dynamically loaded plugin changes.
  - `di_cfg.enabled = False` skips all DI adapters and `GeneratedBindings` cleanly (AC 9).
- [ ] **Step 2: Run `pytest tests/test_di_graph.py -v` and verify RED**
- [ ] **Step 3: Implement `build_analysis_context` and `analyze_impact_graph` in `src/pytest_ast_impact/graph.py`**
- [ ] **Step 4: Run `pytest tests/test_graph.py tests/test_di_graph.py -v` and verify GREEN**
- [ ] **Step 5: Commit** `feat(di): integrate single-pass DI edges and generated bindings into graph BFS`

---

### Task 5: Layer 2 Automated Binding Sync Scanners & CLI (`di/scanners.py`, `di/sync.py`)

**Files:**
- Create: `src/pytest_ast_impact/di/scanners.py`
- Create: `src/pytest_ast_impact/di/sync.py`
- Modify: `pyproject.toml` (add `[project.scripts]` `pytest-ast-impact-sync = "pytest_ast_impact.di.sync:main"`)
- Create: `.pre-commit-hooks.yaml`
- Test: `tests/test_di_sync.py`

**Interfaces:**
- Consumes (`di/base.py`): `AnalysisContext`, `GeneratedBindings`
- Consumes (`config.py`): `DIConfig`, `PluginConfig`, `load_config`, `match_glob`
- Consumes (`graph.py`): `build_analysis_context`
- Produces (`di/scanners.py`):
  - `DiscoveredBinding(source: str, target: str, kind: Literal["module", "file"], scanner: str)`
  - `scan_string_refs(ctx: AnalysisContext) -> list[DiscoveredBinding]`
  - `scan_entry_points(ctx: AnalysisContext) -> list[DiscoveredBinding]`
  - `scan_config_files(ctx: AnalysisContext, config_globs: Sequence[str]) -> list[DiscoveredBinding]`
  - `run_sync_scanners(ctx: AnalysisContext, cfg: DIConfig) -> tuple[GeneratedBindings, list[DiscoveredBinding]]`
- Produces (`di/sync.py`):
  - `serialize_bindings_toml(bindings: GeneratedBindings) -> str`
  - `main(argv: list[str] | None = None) -> int` supporting `--root`, `--check`, `--dry-run`, `--explain`

- [ ] **Step 1: Write failing tests in `tests/test_di_sync.py`** covering:
  - `scan_string_refs`: detects `importlib.import_module("pkg.plugins.a")` and `"pkg.plugins.b:Handler"` validated against `ctx.known_src_modules`, while ignoring URLs (`"https://example.com/a.b"`), versions (`"1.2.3"`), and non-existent module strings (AC 8, Review Focus #5).
  - `scan_entry_points`: parses `[project.entry-points]` in `pyproject.toml` and binds plugin target modules to modules calling `entry_points(group="...")` or `entry_points().select(group="...")`.
  - `scan_config_files`: scans `.toml`, `.json`, `.yaml`/`.yml`, `.ini` files matching `sync_config_globs`, extracts known module references, and logs warnings without crashing on invalid UTF-8 or malformed JSON/TOML files (Review Focus #5).
  - `serialize_bindings_toml`: deterministic sorted output, round-trips cleanly through `load_generated_bindings()`.
  - CLI `main()`: writes `.ast-impact-bindings.toml`, `--check` exits `0` when up to date and `1` when stale/missing, `--dry-run --explain` prints scanner provenance without writing.
- [ ] **Step 2: Run `pytest tests/test_di_sync.py -v` and verify RED**
- [ ] **Step 3: Implement `src/pytest_ast_impact/di/scanners.py`, `src/pytest_ast_impact/di/sync.py`, update `pyproject.toml`, and add `.pre-commit-hooks.yaml`**
- [ ] **Step 4: Run `pytest tests/test_di_sync.py -v` and verify GREEN**
- [ ] **Step 5: Commit** `feat(di): add pytest-ast-impact-sync CLI and static binding scanners`

---

### Task 6: Plugin Integration, `--impact-explain`, `--impact-report`, Docs & Full Verification

**Files:**
- Modify: `src/pytest_ast_impact/plugin.py`
- Modify: `tests/test_plugin.py`
- Modify: `README.md`
- Modify: `docs/ROADMAP.md`

**Interfaces:**
- Consumes (`config.py`): `load_generated_bindings`, `DIReportSummary`, `ConfigError`
- Consumes (`graph.py`): `analyze_impact_graph`
- Consumes (`di/__init__.py`): `DIAdapterError`
- Updates (`plugin.py`):
  - `build_impact_plan()`: loads generated bindings, invokes `analyze_impact_graph()`, catches `DIAdapterError` / `ConfigError` → `mode="full_fallback"` with warning.
  - `serialize_report()`: includes `"di"` section when `plan.di is not None`.
  - `pytest_terminal_summary()`: prints active DI adapters and traversed DI edges under `--impact-explain`.

- [ ] **Step 1: Write failing end-to-end `pytester` tests in `tests/test_plugin.py`** covering:
  - End-to-end `subtype` selection (`PostgresRepo(UserRepo)` change selects `test_users.py` importing only `UserRepo`) + `--impact-explain` & `--impact-report` `"di"` schema check (AC 1).
  - End-to-end `fastapi` override & `Depends` selection (AC 3).
  - End-to-end `pytest_plugins` inside `tests/web/conftest.py` (AC 6).
  - End-to-end `pytest-ast-impact-sync` → `.ast-impact-bindings.toml` → editing `config/services.yaml` or string-loaded plugin selects impacted test (AC 8).
  - Malformed `.ast-impact-bindings.toml` and failing DI adapter triggering `mode="full_fallback"` with warning (Review Focus #3 & #4).
  - `[tool.pytest_ast_impact.di] enabled = false` disabling both Layer 1 and Layer 2 (AC 9).
- [ ] **Step 2: Run `pytest tests/test_plugin.py -v` and verify RED**
- [ ] **Step 3: Implement `plugin.py` integration and update `README.md` + `docs/ROADMAP.md`**
- [ ] **Step 4: Run full verification suite:**
  - `ruff check .`
  - `ruff format --check .`
  - `mypy --python-executable /opt/pipx/venvs/pytest/bin/python src scripts tests`
  - `coverage run --source=pytest_ast_impact -m pytest -v` and `coverage report --show-missing --fail-under=90`
- [ ] **Step 5: Commit** `feat(di): wire DI adapters and binding sync into pytest plugin and docs`
