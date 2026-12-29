# Design Specification: `pytest-ast-impact` `0.4.0` — Subtype DI Precision, Diff-Hunk Symbol Scoping, Provenance Tracing & Boundaries

**Date:** 2026-12-29
**Status:** Approved (Auto-Reviewed)
**Target Release:** `pytest-ast-impact` `0.4.0`
**Depends On:** [v0.1.0 Spec](2026-12-28-pytest-ast-impact-design.md), [v0.2.0 DI Spec](2026-12-28-di-adapter-architecture-design.md), [v0.3.0 Precision Spec](2026-12-28-v03-precision-improvements-design.md)
**Runtime Dependencies:** `pytest>=7.0` + Python 3.11+ standard library only (zero new runtime dependencies)

---

## 1. Intent & Context

Evaluation of `pytest-ast-impact==0.3.0` on `jasonwmcswain/stagerail` (134 `test_*.py` files) improved pass rate from **9/14 → 11/14** and reduced leaf Python edits from **133/134 → 8/134 (94.0% reduction, 4.4× faster)** with **100% runtime breakage recall**. Two remaining failure areas (3 scenarios: `02_transitive_core_module`, `03_fastapi_di_provider`, `14_runtime_recall_di`) still select **62/134** tests (53.7% reduction) due to two generalizable root causes:

1. **Transitive `SubtypeAdapter` Collapse & Sibling Boomerang (+31 to +40 false-positive tests):** When a composition root (`composition/container.py`) enters BFS transitively (e.g., via `dashboard/deps.py`), an unrelated fallback subclass inside `container.py` (`class UnconfiguredTicketSystem(TicketSystemPort)`) fires `container -> contracts.tickets.protocols`, which then boomerangs through `reverse_graph` into every sibling ticket integration (`jira`, `github_issues`, `gitlab_issues`, `linear`) and chains into `api.app` and `orchestration.engine`.
2. **Composition-Root Symbol Collapsing & Lazy-Import Hubs:** Symbol-level pruning in `0.3.0` applies only to `__init__.py` barrels, not to regular `.py` modules or large composition roots (`container.py`, `cli/serve.py`), and `git_diff.py` only inspects filenames rather than diff hunks.
3. **Lack of Built-In Provenance & Hub Diagnostics:** Users currently have no CLI flag (`--impact-trace`) to inspect the exact shortest path explaining why a test was selected, nor a top-hub fan-out summary in `--impact-explain`.
4. **No Explicit Escape Hatch for Multi-Command CLI Dispatchers:** Dispatcher modules (`cli/serve.py:main`) register every subcommand handler via `argparse.set_defaults(handler=...)`; teams need an opt-in, auditable `[tool.pytest_ast_impact.boundaries]` mechanism without weakening default soundness.

`pytest-ast-impact` `0.4.0` solves all four gaps while maintaining 100% runtime breakage recall, single-pass AST parsing, and zero new runtime dependencies.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Direct-only, non-boomerang `SubtypeAdapter` (Enhancement 1):**
   - Default `di.subtype_propagation = "direct"` fires `subtype` edges (`impl_mod -> protocol_mod`) only when `impl_mod` itself (or a directly modified base class of that subclass) was directly modified — never when `impl_mod` is merely visited transitively via an unrelated import (and skips `di.container_modules` unless directly modified).
   - Default `di.prune_sibling_subtypes = true` tags BFS nodes reached solely via `subtype` edges as `via_subtype=True` and prevents boomeranging from a `via_subtype=True` protocol module into sibling modules whose *only* AST usage of that protocol module is defining another subclass (`class SiblingImpl(Protocol)`).
2. **Diff-hunk AST symbol scoping & intra-module definition graph (Enhancement 2):**
   - Parse unified diff hunks (`git diff --no-renames -U0`) to map changed lines in modified `.py` files to top-level AST symbols (`FunctionDef`, `AsyncFunctionDef`, `ClassDef` method bodies).
   - Any top-level/structural edit (imports, decorators, class bases, class-body assignments, module globals, added/deleted files, or unparseable diff) falls back to whole-module dirty (`"*"`) for **100% import-time crash recall**.
   - Build a single-pass intra-module symbol dependency table separating top-level imports from function-local (lazy) imports so a body-only edit to `DashboardDeps` taints `container.build_container` and `container.build_fastapi_app`, **not** `container.build_config_source` or unrelated lazy-imported CLI commands.
3. **Shortest-path provenance (`--impact-trace`) & hub fan-out summary (Enhancement 3):**
   - Record BFS shortest-path parent pointers `(prev_node, edge_kind, detail)` during traversal.
   - Add `--impact-trace=<test_path>` CLI flag printing the exact shortest dependency chain for matching selected test file(s).
   - Report the top 3 fan-out hubs in `--impact-explain` and include `"top_hubs"` and `"traces"` in `--impact-report` JSON.
4. **Opt-in boundary seams (`[tool.pytest_ast_impact.boundaries]`) (Enhancement 4):**
   - Support `stop_traversal_globs` (stops outbound propagation from matching modules when not directly modified) and `ignore_lazy_imports_in` (ignores function-local lazy imports inside matching dispatcher modules). Default empty = 100% sound.

### Non-Goals
- **Inter-procedural dynamic call-graph / runtime tracing:** All analysis remains purely static AST + `git diff`.
- **Cross-file type inference beyond local symbol imports:** Intra-module symbol dependencies use AST name/attribute references and imported symbol bindings.

### Anti-Goals
- **Weakening default import-time soundness:** Top-level edits, syntax errors, new/deleted files, and unconfigured `boundaries` MUST remain 100% module-level fail-safe.
- **Breaking v0.1/v0.2/v0.3 public APIs:** `find_affected_test_files()`, `analyze_impact_graph()`, `get_changed_files()`, and existing `--impact-report` JSON keys remain backward-compatible.

---

## 3. Detailed Component Design

### 3.1 `config.py` — New Configuration & Provenance Models

1. **New `DIConfig` fields** (`[tool.pytest_ast_impact.di]`):
   - `subtype_propagation: Literal["direct", "transitive", "off"] = "direct"`
   - `prune_sibling_subtypes: bool = True`
   - Validation: raise `ConfigError` if `subtype_propagation` is not one of `"direct"`, `"transitive"`, `"off"` or if `prune_sibling_subtypes` is not `bool`.

2. **New `BoundariesConfig` dataclass** (`[tool.pytest_ast_impact.boundaries]`):
   ```python
   @dataclass(frozen=True)
   class BoundariesConfig:
       stop_traversal_globs: tuple[str, ...] = ()
       ignore_lazy_imports_in: tuple[str, ...] = ()
   ```
   - Added to `PluginConfig`:
     - `symbol_level_diff: bool = True`
     - `boundaries: BoundariesConfig = field(default_factory=BoundariesConfig)`

3. **New Provenance & Hub Models** (in `config.py`, attached to `ImpactPlan`):
   ```python
   @dataclass(frozen=True)
   class TraceStep:
       source: str
       target: str
       edge_kind: str
       detail: str = ""


   @dataclass(frozen=True)
   class HubStat:
       node: str
       count: int
       edge_kind: str = ""
   ```
   - Added to `ImpactPlan`:
     - `traces: Mapping[str, tuple[TraceStep, ...]] = field(default_factory=dict)` (keyed by worktree-relative POSIX path of each selected test file)
     - `top_hubs: tuple[HubStat, ...] = ()` (top 3 modules / DI edges by unique downstream selected test count)

### 3.2 `git_diff.py` — Diff-Hunk Line Extraction

Add pure parser + worktree helper:
- `parse_unified_diff_hunks(diff_text: str) -> dict[str, frozenset[int] | None]`:
  - Parses `git diff --no-renames -U0` output.
  - Tracks current file path from `+++ b/<path>` (handling quoted C-escaped git paths or `+++ /dev/null` for deleted files → maps deleted file from `--- a/<path>` to `None`).
  - Parses `@@ -old_start[,old_count] +new_start[,new_count] @@`:
    - If `new_count == 0` (pure deletion): records `max(1, new_start)` as a changed line (so deleting lines inside a function body marks that function dirty, and deleting top-level lines marks top-level dirty).
    - If `new_count > 0` (or omitted, meaning 1 line): records `range(new_start, new_start + new_count)`.
  - Binary files (`Binary files ... differ`) map to `None` (whole-module dirty).
- `get_changed_lines(base_ref: str = "origin/main", cwd: Path | None = None) -> dict[Path, frozenset[int] | None]`:
  - Resolves `worktree_root` and `merge_base` (same as `get_changed_files`).
  - Runs `git diff --no-renames -U0 <merge_base>...HEAD -- '*.py'` and `git diff --no-renames -U0 HEAD -- '*.py'`.
  - Merges line sets per resolved `.py` path: if a file is `None` (deleted/binary) in either diff, or untracked/new (`git ls-files --others`), its value is `None` (whole-module dirty). Otherwise union of changed 1-indexed line numbers in the current file!
  - Note: To keep line numbers accurate against the *current* working-tree file when a file has both committed branch edits and uncommitted edits, diffing `git diff --no-renames -U0 <merge_base> -- '*.py'` directly compares the merge-base tree against the current working tree in **one single git command**! (And staged-only changes vs working tree are already included in `git diff <merge_base>` because `git diff <commit>` diffs `<commit>` against the working tree!). That guarantees 100% accurate current-file line numbers with zero line-offset drift between committed and unstaged hunks!

### 3.3 `symbols.py` — Diff-Hunk AST Mapping, Intra-Module Symbol Graph & Sibling Subtype Detection

New module: `src/pytest_ast_impact/symbols.py` (stdlib `ast` only, single-pass on already-parsed `tree`):

1. **`map_changed_lines_to_symbols(tree: ast.AST, changed_lines: frozenset[int] | None) -> frozenset[str] | None`:**
   - If `changed_lines is None` or `not changed_lines` or not `isinstance(tree, ast.Module)`: returns `None` (whole module dirty).
   - Computes safe body line spans for each top-level `FunctionDef` / `AsyncFunctionDef` (from first statement in `body` to `end_lineno`, strictly excluding decorators and signature line!) and each top-level `ClassDef` (only the body spans of methods `FunctionDef`/`AsyncFunctionDef` inside `cls.body`, strictly excluding class decorators, base classes, class signature, and class-body assignments/fields!).
   - For every line number `ln` in `changed_lines`:
     - If `ln` falls inside a top-level function's safe body span → adds `func.name` to `dirty_symbols`.
     - Else if `ln` falls inside a top-level class method's safe body span → adds `cls.name` to `dirty_symbols`.
     - Else (line is top-level, in imports, in a signature/decorator/base class, in a class-body field, or outside any safe body) → immediately returns `None` (whole-module dirty — 100% fail-safe!).
   - Returns `frozenset(dirty_symbols)` if non-empty, else `None`.

2. **`ModuleSymbolGraph` & `build_module_symbol_graph(tree, current_module, is_package, symbol_imports, barrel_map, known_src_modules)`:**
   ```python
   @dataclass(frozen=True)
   class SymbolRef:
       module: str
       symbol: str | None  # None means whole-module reference (e.g. `import mod`)
       is_lazy: bool  # True if imported inside a function/method body


   @dataclass(frozen=True)
   class ModuleSymbolGraph:
       module_name: str
       defined_symbols: frozenset[str]
       # Top-level (import-time) references outside def/class bodies
       top_level_refs: frozenset[SymbolRef]
       # For each top-level def/class name -> transitive closure of SymbolRefs (including sibling calls/refs & lazy imports inside that def/class)
       symbol_deps: Mapping[str, frozenset[SymbolRef]]
       # Reverse intra-module lookup: (imported_mod, imported_sym_or_None) -> set of local top-level symbols that depend on it (or "*" for top-level module execution)
       inbound_symbol_map: Mapping[tuple[str, str | None], frozenset[str]]
   ```
   - **How intra-module closure works:**
     - Walks each top-level `FunctionDef`, `AsyncFunctionDef`, `ClassDef`, and top-level assignment `Assign`/`AnnAssign`:
       - Collects all `ast.Name` / `ast.Attribute` references and any function-local `ast.Import` / `ast.ImportFrom` (tagged `is_lazy=True`, skipped if the module matches `boundaries.ignore_lazy_imports_in`!).
       - Resolves imported names via `symbol_imports` (already barrel-resolved) and local lazy imports via `_resolve_import_ref(...)`.
       - Records sibling references (when a referenced `Name` is in `defined_symbols`).
     - Runs a fast fixed-point closure over sibling references (`A` references `B` → `A` inherits `B`'s `SymbolRef`s).
     - Builds `inbound_symbol_map`: if `(mod, sym)` is used in top-level executable code (not just a top-level `import` statement, e.g., module-level call/assignment/class base), maps `(mod, sym) -> {"*"}`; if used inside `def foo` / `class Bar`, maps `(mod, sym) -> {"foo", "Bar"}`.
     - **Important subtlety for top-level `from dep import X [as Y]` statements:**
       - Merely writing `from dep import X [as Y]` at top-level executes `dep` at import time (so if `dep` has a **whole-module `"*"`** edit, `M` is tainted as `"*"`!).
       - If `dep` has a **body-only edit to `X`** (`dep` dirty symbols = `{"X"}`), `M` ALWAYS marks the imported alias `Y` itself as dirty on `M` (preserving facade/re-export recall for downstream `from M import Y`), PLUS any local `def`/`class` in `M` that references `Y` (e.g., `container.build_container` and `container.build_fastapi_app`, NOT `container.build_config_source`!).
       - If `dep` has a body-only edit to `Z` which `M` didn't import, `M` is NOT tainted at all!

3. **`is_subtype_only_consumer(tree: ast.AST, protocol_module: str, mod: ModuleInfo, known_src_modules: frozenset[str]) -> bool`:**
   - Used for Enhancement 1 anti-boomerang sibling pruning.
   - Returns `False` immediately if `mod.is_test` is `True` (never prune test files / conformance tests!).
   - Collects all local alias names in `mod.symbol_imports` that resolve to `protocol_module` (directly or via `mod.barrel_map`).
   - Walks `tree` skipping `Import`/`ImportFrom` statements and `ClassDef.bases`:
     - If ANY local alias for `protocol_module` appears anywhere outside `ClassDef.bases` (e.g., function parameter/return type annotations, variable annotations, calls, assignments, `isinstance`, DI wiring, etc.), returns `False` (it is a real consumer!).
   - Returns `True` only if at least one `ClassDef.bases` references `protocol_module` AND zero non-base references exist.

### 3.4 `graph.py` — Unified Symbol-Scoped BFS, Anti-Boomerang Subtypes, Provenance & Boundaries

1. **BFS Frontier State:**
   - Track dirty symbols per module: `dirty_symbols: dict[str, set[str] | None]` where `None` means whole-module `"*"` dirty, and `set[str]` means only those specific top-level symbols are dirty.
   - Track subtype-only arrival: `via_subtype_only: set[str]` for protocol modules reached solely via `subtype` edges (upgraded to normal if reached via a direct edit or non-subtype edge).
   - Track shortest-path provenance: `parent: dict[str | Path, tuple[str | Path | None, str, str]]` (`node -> (prev_node, edge_kind, detail)`).
2. **Enhancement 1 (`SubtypeAdapter` rules):**
   - `di_cfg.subtype_propagation == "off"`: never fire `edge.kind == "subtype"` edges.
   - `di_cfg.subtype_propagation == "direct"` (default): fire `edge.kind == "subtype"` ONLY when `edge.provider` was **directly modified** in `changed_files` (never transitively via BFS). Furthermore, when `symbol_level_diff=True` and `dirty_syms` is narrowed (`set[str]`), only fire a `subtype` edge if its subclass name (parsed from `edge.detail` prefix `"ClassName("`) is in `dirty_syms`.
   - `di_cfg.subtype_propagation == "transitive"`: fire `subtype` edges transitively during BFS, EXCEPT skip `edge.provider` if its path matches `di_cfg.container_modules` and it was NOT directly modified.
   - `di_cfg.prune_sibling_subtypes == True` (default): when a `protocol_mod` is dequeued with `via_subtype=True`, before propagating to a `src` consumer `consumer_path` in `reverse_graph[protocol_mod]`, check `is_subtype_only_consumer(...)`: if `True`, skip boomerang propagation into that sibling implementation! Always propagate into test files and real callers/consumers.
3. **Enhancement 2 (Symbol-scoped propagation & DI interaction):**
   - Non-subtype DI edges (`di_binding`, `di_override`, `pytest_plugin`, `generated_binding`) remain module-level (preserving 100% third-party `DIAdapter` compatibility) and taint `edge.consumer` as whole-module `None` (`"*"`) when fired.
   - When `symbol_level_diff=True` and `changed_lines` is provided:
     - For each changed `.py` file under `src_roots`: compute `dirty = map_changed_lines_to_symbols(tree, changed_lines.get(path))`.
     - When propagating from `current_mod` with `dirty_syms` (a non-empty `set[str]`, NOT `None`) to a `src` consumer `consumer_mod` (which has a `ModuleSymbolGraph`):
       - Look up which local symbols in `consumer_mod` depend on `(current_mod, sym)` for `sym in dirty_syms` or `(current_mod, None)`.
       - If NO local symbol in `consumer_mod` references or re-exports any dirty symbol from `current_mod` (and `current_mod` is not used in top-level executable code of `consumer_mod`), **do not taint `consumer_mod`**!
       - If specific local symbols `S` in `consumer_mod` depend on or re-export them, enqueue `consumer_mod` with `dirty_syms = S` (narrowing propagation through composition roots like `container.py`!).
       - If `"*"` is in the dependent symbols (top-level execution in `consumer_mod`), upgrade `consumer_mod` to whole-module dirty (`None`).
     - When propagating to a `test` consumer: if the test imports `current_mod` solely via `from current_mod import A` and `dirty_syms` is `{"B"}` (and `A` is not in `dirty_syms`, and the test doesn't `import current_mod` or `from current_mod import *`), skip; otherwise select the test!
   - When `symbol_level_diff=False` or `dirty_syms is None` (whole-module dirty): behaves identically to `0.3.0` module-level BFS!
4. **Enhancement 3 (Provenance Traces & Top Fan-Out Hubs):**
   - Reconstruct shortest path `tuple[TraceStep, ...]` for every selected test file from `parent` pointers.
   - Compute `top_hubs`: for each intermediate node (module or DI edge) appearing in selected test traces, count how many distinct selected test files pass through it, and return the top 3 `HubStat(node, count, edge_kind)` sorted by `(-count, node)`.
5. **Enhancement 4 (`BoundariesConfig`):**
   - `ignore_lazy_imports_in`: when building `ModuleSymbolGraph` and import edges for a file matching any glob in `boundaries.ignore_lazy_imports_in`, skip `ast.Import` / `ast.ImportFrom` statements nested inside `FunctionDef` / `AsyncFunctionDef` bodies.
   - `stop_traversal_globs`: during BFS, if a `src` module matches `boundaries.stop_traversal_globs` AND was NOT directly modified in `changed_files`, stop outbound **`src -> src` and DI** propagation from it while **still allowing direct test files** (`src -> test`) importing that module to be selected.

### 3.5 `plugin.py` — CLI `--impact-trace`, `--impact-explain`, and `--impact-report`

- **New CLI flag:** `--impact-trace` (`action="store", default=None`, help: `"Print the shortest dependency trace explaining why a specific test file was selected."`).
- In `build_impact_plan()`:
  - When `plugin_cfg.symbol_level_diff` is `True`, call `get_changed_lines(base_ref=effective_base_ref, cwd=worktree_root)` (falling back gracefully to `None` if needed) and pass `changed_lines`, `symbol_level_diff=plugin_cfg.symbol_level_diff`, and `boundaries=plugin_cfg.boundaries` into `analyze_impact_graph()`.
  - Store `traces` and `top_hubs` on `ImpactPlan`.
- In `pytest_terminal_summary()`:
  - When `--impact-explain` is enabled: if `plan.top_hubs` is non-empty, print `top_fanout_hubs:` listing the top 3 hubs (`  - <node> (+<count> tests)`).
  - When `--impact-trace=<target>` is specified (works with or without `--impact-explain`):
    - Match `<target>` against `plan.traces` keys (exact relative POSIX match, or suffix match so `test_validate.py` matches `tests/unit/cli/test_validate.py`).
    - Print a dedicated `ast-impact trace` section showing the multi-line chain:
      ```text
      tests/unit/cli/test_validate.py:
        stagerail.dashboard.deps
          --[import]--> stagerail.composition.container (build_fastapi_app)
          --[lazy_import]--> stagerail.cli.serve (run_serve)
          --[import]--> tests/unit/cli/test_validate.py
      ```
    - If `<target>` was not selected, print `<target>: not selected`.
- In `serialize_report(plan)`:
  - Keep all existing v0.1/v0.2/v0.3 keys unchanged.
  - Add `"top_hubs": [{"node": h.node, "count": h.count, "edge_kind": h.edge_kind} for h in plan.top_hubs]`.
  - Add `"traces": {test_rel: [{"source": s.source, "target": s.target, "edge_kind": s.edge_kind, "detail": s.detail} for s in steps] for test_rel, steps in sorted(plan.traces.items())}`.
- Bump version to `0.4.0` in `pyproject.toml` and `src/pytest_ast_impact/__init__.py`.

---

## 4. Acceptance Criteria

1. **Direct-Only `SubtypeAdapter` (No Composition-Root Collapse):** Editing `src/pkg/dashboard/deps.py` (imported by `src/pkg/composition/container.py`, which also defines `class UnconfiguredTicket(TicketPort)`) does **NOT** trigger `container -> tickets.protocols` or select Jira/GitHub/Linear ticket tests under default `subtype_propagation = "direct"`.
2. **Anti-Boomerang Sibling Pruning:** Directly editing `src/pkg/tickets/jira.py` (`class JiraClient(TicketPort)`) selects conformance/consumer tests importing `TicketPort` (`tests/test_ticket_consumer.py`), while **NOT** boomeranging into sibling `src/pkg/tickets/linear.py` (`class LinearClient(TicketPort)`) or `tests/test_linear.py` when `prune_sibling_subtypes = true`.
3. **Diff-Hunk Symbol Scoping Through Composition Root:** A body-only edit to `DashboardDeps` in `src/pkg/dashboard/deps.py` taints `container.build_fastapi_app` (selecting dashboard tests), while **NOT** tainting `container.build_config_source` or `tests/cli/test_validate.py` (`from pkg.composition.container import build_config_source`).
4. **Top-Level / Structural Edit Fail-Safe:** Editing an import, module-level statement, decorator, or base class in `src/pkg/dashboard/deps.py` (or setting `symbol_level_diff = false`) falls back to whole-module `"*"` dirty, preserving 100% import-time crash recall.
5. **Lazy Import Scoping:** A function-local `import pkg.composition.container` inside `run_serve()` in `src/pkg/cli/serve.py` does NOT taint a test importing an unrelated function `from pkg.cli.serve import format_version`.
6. **Provenance `--impact-trace` & Top Fan-Out Hubs:** Running `pytest --impacted-only --impact-trace=tests/web/test_b.py --impact-explain --impact-report=out.json` prints the exact shortest path chain, prints `top_fanout_hubs`, and populates `"traces"` and `"top_hubs"` in `out.json`.
7. **Opt-In `boundaries` (`ignore_lazy_imports_in` & `stop_traversal_globs`):** Configuring `ignore_lazy_imports_in = ["src/pkg/cli/serve.py"]` or `stop_traversal_globs = ["src/pkg/cli/serve.py"]` isolates cross-subcommand dispatcher traversal while keeping default unconfigured behavior 100% sound.
8. **Zero Regression:** All existing tests pass, `ruff check .` (including Bandit `S`), `ruff format --check .`, strict `mypy`, and `coverage report --fail-under=90` pass.
