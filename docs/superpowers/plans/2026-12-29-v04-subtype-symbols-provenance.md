# `pytest-ast-impact` `0.4.0` — Parallel Implementation Plan

> **For agentic workers:** Executed via `superpowers:dispatching-parallel-agents` in two disjoint-file waves (Wave 1: 3 parallel agents; Wave 2: 2 parallel agents), followed by whole-branch review and verification.

**Goal:** Implement v0.4.0 — direct-only non-boomerang `SubtypeAdapter` propagation, diff-hunk AST symbol scoping & intra-module symbol graph, shortest-path provenance (`--impact-trace` & `top_hubs`), and opt-in `[tool.pytest_ast_impact.boundaries]`.

**Architecture:** Three independent core modules implemented concurrently in Wave 1 (`symbols.py`, `git_diff.py`, `config.py`), integrated concurrently across disjoint files in Wave 2 (`graph.py` and `plugin.py` + docs + `0.4.0` bump).

**Tech Stack:** Python >= 3.11 (stdlib only), `pytest>=7.0`, `pytester`, `ruff` (with Bandit `S`), `mypy --strict`, `coverage.py` (`>=90%`).

**Spec:** `docs/superpowers/specs/2026-12-29-v04-subtype-symbols-provenance-design.md`

## Global Constraints

- Zero new runtime dependencies beyond `pytest>=7.0` (Python 3.11+ stdlib only).
- Single-pass AST parsing preserved; 100% fail-safe whole-module `"*"` fallback on top-level/structural edits, syntax errors, deleted/new files, or `symbol_level_diff = false`.
- Every parallel agent edits ONLY its assigned files (strictly disjoint write sets per wave).

## Review Focus

1. **Composition-root `SubtypeAdapter` collapse & sibling boomerang:** Editing `dashboard/deps.py` reaching `container.py` (containing `UnconfiguredTicket(TicketPort)`) must NOT fire `container -> tickets.protocols`, and directly editing `jira.py` must NOT boomerang into sibling `linear.py` while still selecting protocol consumers/conformance tests.
2. **Body-only vs. top-level diff hunks (including pure-deletion hunks `d == 0`):** Pure deletion inside a function body marks that function dirty; editing a decorator, base class, signature, or module-level statement falls back to whole-module `None` (`"*"`).
3. **Non-`__init__.py` re-export facade preservation under `symbol_level_diff`:** `from dep import X as Y` in regular module `M` propagates dirty symbol `Y` on `M` so `from M import Y` still taints downstream tests while `from M import unrelated` does not.
4. **Lazy import isolation & `boundaries` seams:** Function-local `import` inside `run_serve()` taints only `run_serve` (and callers of `run_serve`), and `stop_traversal_globs` blocks `src -> src`/DI propagation while still allowing direct test files (`src -> test`).
5. **Shortest-path `--impact-trace` & `top_hubs` accuracy:** Traces reflect the actual shortest path (including edge kinds `import`, `lazy_import`, `subtype`, `di_binding`, etc.) and `top_hubs` ranks intermediate nodes by distinct selected test count.

---

## Wave 1 — Parallel Core Modules (3 Disjoint Agents)

### Wave 1A: `symbols.py` (Diff-Hunk AST Mapping, Intra-Module Symbol Graph & Sibling Subtype Detection)
- **Owns:** `src/pytest_ast_impact/symbols.py`, `tests/test_symbols.py`
- **Produces:**
  - `SymbolRef(module: str, symbol: str | None, is_lazy: bool)`
  - `ModuleSymbolGraph(module_name: str, defined_symbols: frozenset[str], top_level_refs: frozenset[SymbolRef], symbol_deps: Mapping[str, frozenset[SymbolRef]], inbound_symbol_map: Mapping[tuple[str, str | None], frozenset[str]], imported_from_module: Mapping[str, frozenset[str] | None])`
  - `map_changed_lines_to_symbols(tree: ast.AST, changed_lines: frozenset[int] | None) -> frozenset[str] | None`
  - `build_module_symbol_graph(tree: ast.AST, current_module: str, is_package: bool, symbol_imports: Mapping[str, str], barrel_map: Mapping[str, BarrelExports], known_src_modules: frozenset[str], *, ignore_lazy_imports: bool = False) -> ModuleSymbolGraph`
  - `is_subtype_only_consumer(tree: ast.AST, protocol_module: str, mod: ModuleInfo, known_src_modules: frozenset[str]) -> bool`

### Wave 1B: `git_diff.py` (Unified Diff-Hunk Line Extraction)
- **Owns:** `src/pytest_ast_impact/git_diff.py`, `tests/test_git_diff.py`
- **Produces:**
  - `parse_unified_diff_hunks(diff_text: str) -> dict[str, frozenset[int] | None]`
  - `get_changed_lines(base_ref: str = "origin/main", cwd: Path | None = None) -> dict[Path, frozenset[int] | None]` (using `git diff --no-renames -U0 <merge_base> -- '*.py'` + untracked `.py` -> `None`)

### Wave 1C: `config.py` (v0.4.0 Config Options & Provenance Models)
- **Owns:** `src/pytest_ast_impact/config.py`, `tests/test_config.py`
- **Produces:**
  - `SubtypePropagation = Literal["direct", "transitive", "off"]`
  - `DIConfig.subtype_propagation: SubtypePropagation = "direct"`
  - `DIConfig.prune_sibling_subtypes: bool = True`
  - `BoundariesConfig(stop_traversal_globs: tuple[str, ...] = (), ignore_lazy_imports_in: tuple[str, ...] = ())`
  - `PluginConfig.symbol_level_diff: bool = True`
  - `PluginConfig.boundaries: BoundariesConfig = field(default_factory=BoundariesConfig)`
  - `TraceStep(source: str, target: str, edge_kind: str, detail: str = "")`
  - `HubStat(node: str, count: int, edge_kind: str = "")`
  - `ImpactPlan.traces: Mapping[str, tuple[TraceStep, ...]] = field(default_factory=dict)`
  - `ImpactPlan.top_hubs: tuple[HubStat, ...] = ()`

---

## Wave 2 — Parallel Integration (2 Disjoint Agents)

### Wave 2A: `graph.py` Integration
- **Owns:** `src/pytest_ast_impact/graph.py`, `tests/test_graph.py`, `tests/test_di_graph.py`
- **Locked Signatures:**
  - `GraphAnalysisResult(affected_tests: frozenset[Path], di_summary: DIReportSummary | None, traces: Mapping[str, tuple[TraceStep, ...]], top_hubs: tuple[HubStat, ...])`
  - `analyze_impact_graph_detailed(changed_files, worktree_root, src_roots, test_roots, di_cfg=None, generated_bindings=None, bindings_file_loaded=False, *, strict_init_ancestors=False, test_file_globs=DEFAULT_TEST_FILE_GLOBS, changed_lines=None, symbol_level_diff=True, boundaries=None) -> GraphAnalysisResult`
  - Keeps `analyze_impact_graph(...)` and `find_affected_test_files(...)` 100% backward-compatible (thin wrappers over `analyze_impact_graph_detailed`).

### Wave 2B: `plugin.py`, Version `0.4.0`, Docs, and E2E Tests
- **Owns:** `src/pytest_ast_impact/plugin.py`, `pyproject.toml`, `src/pytest_ast_impact/__init__.py`, `README.md`, `docs/ROADMAP.md`, `tests/test_plugin.py`
- **Updates:**
  - Adds `--impact-trace` CLI option, calls `get_changed_lines()` when `symbol_level_diff=True`, invokes `analyze_impact_graph_detailed(...)`.
  - Prints `top_fanout_hubs` in `--impact-explain` and shortest-path chain for `--impact-trace`.
  - Adds `"top_hubs"` and `"traces"` to `serialize_report()`.
  - Bumps version to `0.4.0`, updates `README.md` and `docs/ROADMAP.md`, and adds E2E `pytester` tests for all 8 v0.4.0 acceptance criteria.

---

## Wave 3 — Final Verification, Whole-Branch Review, and PR
1. Full verification (`ruff`, strict `mypy`, `coverage run -m pytest`, `>=90%` floor).
2. Independent whole-branch review over `main..HEAD`; fix any Critical/Important findings via TDD.
3. Commit, push, open PR, and verify GitHub Actions CI green.
