"""Pytest plugin hooks, CLI options, terminal explanation, and JSON report output."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from pytest_ast_impact.config import (
    DEFAULT_BASE_REF,
    ConfigError,
    DIReportSummary,
    ImpactPlan,
    PluginConfig,
    TraceStep,
    find_fallback_reason,
    load_config,
    load_generated_bindings,
    resolve_extra_deps,
)
from pytest_ast_impact.di import DIAdapterError
from pytest_ast_impact.di.diagnostics import (
    find_unmatched_sync_configs,
    format_unmatched_sync_config_notes,
)
from pytest_ast_impact.git_diff import (
    GitDiffError,
    get_changed_files,
    get_changed_lines,
    get_worktree_root,
)
from pytest_ast_impact.graph import analyze_impact_graph_detailed

PLAN_KEY = pytest.StashKey[ImpactPlan]()
CONFIG_KEY = pytest.StashKey[PluginConfig]()
COLLECTED_BEFORE_DESELECTION_KEY = pytest.StashKey[bool]()


def _elapsed_ms(start: float) -> int:
    return max(0, int((time.perf_counter() - start) * 1000))


def _relative_posix(path: Path, root: Path | None) -> str:
    if root is not None:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            pass
    return path.as_posix()


def build_impact_plan(
    cwd: Path,
    base_ref_override: str | None = None,
) -> tuple[ImpactPlan, PluginConfig, bool]:
    """Compute `(ImpactPlan, PluginConfig, is_error_fallback)` for the target directory."""
    start = time.perf_counter()
    fallback_base = base_ref_override or DEFAULT_BASE_REF

    try:
        worktree_root = get_worktree_root(cwd=cwd)
    except GitDiffError as exc:
        plan = ImpactPlan(
            mode="full_fallback",
            base_ref=fallback_base,
            worktree_root=None,
            fallback_reason=str(exc),
            analysis_ms=_elapsed_ms(start),
        )
        return plan, PluginConfig(), True

    try:
        plugin_cfg = load_config(worktree_root)
    except ConfigError as exc:
        plan = ImpactPlan(
            mode="full_fallback",
            base_ref=fallback_base,
            worktree_root=worktree_root,
            fallback_reason=str(exc),
            analysis_ms=_elapsed_ms(start),
        )
        return plan, PluginConfig(), True

    effective_base_ref = base_ref_override or plugin_cfg.base_ref

    try:
        worktree_root, changed_files = get_changed_files(
            base_ref=effective_base_ref,
            cwd=worktree_root,
        )
    except GitDiffError as exc:
        plan = ImpactPlan(
            mode="full_fallback",
            base_ref=effective_base_ref,
            worktree_root=worktree_root,
            fallback_reason=str(exc),
            analysis_ms=_elapsed_ms(start),
        )
        return plan, plugin_cfg, True

    fallback_reason = find_fallback_reason(changed_files, worktree_root, plugin_cfg)
    if fallback_reason is not None:
        plan = ImpactPlan(
            mode="full_fallback",
            base_ref=effective_base_ref,
            worktree_root=worktree_root,
            changed_files=changed_files,
            selected_test_files=None,
            fallback_reason=fallback_reason,
            analysis_ms=_elapsed_ms(start),
        )
        return plan, plugin_cfg, False

    if not changed_files:
        plan = ImpactPlan(
            mode="filtered",
            base_ref=effective_base_ref,
            worktree_root=worktree_root,
            changed_files=frozenset(),
            selected_test_files=frozenset(),
            fallback_reason=None,
            analysis_ms=_elapsed_ms(start),
            di=DIReportSummary(
                enabled=plugin_cfg.di.enabled,
                adapters=(),
                bindings_file_loaded=False,
                edges_indexed=0,
                edges_traversed=0,
            ),
        )
        return plan, plugin_cfg, False

    src_roots = [(worktree_root / r).resolve() for r in plugin_cfg.src_roots]
    test_roots = [(worktree_root / r).resolve() for r in plugin_cfg.test_roots]

    changed_lines: dict[Path, frozenset[int] | None] | None = None
    if plugin_cfg.symbol_level_diff:
        try:
            changed_lines = get_changed_lines(
                base_ref=effective_base_ref,
                cwd=worktree_root,
            )
        except GitDiffError:
            changed_lines = None

    try:
        generated_bindings, bindings_loaded = load_generated_bindings(worktree_root, plugin_cfg.di)
        analysis = analyze_impact_graph_detailed(
            changed_files=changed_files,
            worktree_root=worktree_root,
            src_roots=src_roots,
            test_roots=test_roots,
            di_cfg=plugin_cfg.di,
            generated_bindings=generated_bindings,
            bindings_file_loaded=bindings_loaded,
            strict_init_ancestors=plugin_cfg.strict_init_ancestors,
            test_file_globs=plugin_cfg.test_file_globs,
            changed_lines=changed_lines,
            symbol_level_diff=plugin_cfg.symbol_level_diff,
            boundaries=plugin_cfg.boundaries,
        )
    except (ConfigError, DIAdapterError) as exc:
        plan = ImpactPlan(
            mode="full_fallback",
            base_ref=effective_base_ref,
            worktree_root=worktree_root,
            changed_files=changed_files,
            selected_test_files=None,
            fallback_reason=str(exc),
            analysis_ms=_elapsed_ms(start),
        )
        return plan, plugin_cfg, True

    extra_selected = resolve_extra_deps(changed_files, worktree_root, plugin_cfg)
    selected = frozenset(analysis.affected_tests | extra_selected)
    traces: dict[str, tuple[TraceStep, ...]] = dict(analysis.traces)
    for extra_path in sorted(extra_selected, key=lambda p: _relative_posix(p, worktree_root)):
        test_rel = _relative_posix(extra_path, worktree_root)
        if test_rel not in traces:
            traces[test_rel] = (
                TraceStep(source="extra_deps", target=test_rel, edge_kind="extra_deps"),
            )

    unmatched_sync_configs = find_unmatched_sync_configs(
        changed_files,
        worktree_root,
        plugin_cfg.di,
        generated_bindings,
        plugin_cfg.extra_deps,
    )

    plan = ImpactPlan(
        mode="filtered",
        base_ref=effective_base_ref,
        worktree_root=worktree_root,
        changed_files=changed_files,
        selected_test_files=selected,
        fallback_reason=None,
        analysis_ms=_elapsed_ms(start),
        di=analysis.di_summary,
        unmatched_sync_configs=unmatched_sync_configs,
        traces=traces,
        top_hubs=analysis.top_hubs,
    )
    return plan, plugin_cfg, False


def serialize_report(plan: ImpactPlan) -> dict[str, Any]:
    """Serialize an `ImpactPlan` into the documented JSON report schema."""
    changed_list = sorted(_relative_posix(p, plan.worktree_root) for p in plan.changed_files)
    selected_list = (
        sorted(_relative_posix(p, plan.worktree_root) for p in plan.selected_test_files)
        if plan.selected_test_files is not None
        else None
    )
    payload: dict[str, Any] = {
        "mode": plan.mode,
        "base_ref": plan.base_ref,
        "worktree_root": str(plan.worktree_root) if plan.worktree_root is not None else None,
        "fallback_reason": plan.fallback_reason,
        "changed_files": changed_list,
        "selected_test_files": selected_list,
        "stats": {
            "changed_count": len(changed_list),
            "selected_file_count": len(selected_list) if selected_list is not None else None,
            "analysis_ms": plan.analysis_ms,
        },
        "unmatched_sync_configs": list(plan.unmatched_sync_configs),
        "top_hubs": [
            {"node": hub.node, "count": hub.count, "edge_kind": hub.edge_kind}
            for hub in plan.top_hubs
        ],
        "traces": {
            test_rel: [
                {
                    "source": step.source,
                    "target": step.target,
                    "edge_kind": step.edge_kind,
                    "detail": step.detail,
                }
                for step in steps
            ]
            for test_rel, steps in sorted(plan.traces.items())
        },
    }
    if plan.di is not None:
        payload["di"] = {
            "enabled": plan.di.enabled,
            "adapters": list(plan.di.adapters),
            "bindings_file_loaded": plan.di.bindings_file_loaded,
            "edges_indexed": plan.di.edges_indexed,
            "edges_traversed": plan.di.edges_traversed,
        }
    return payload


def _store_state(config: pytest.Config, plan: ImpactPlan, plugin_cfg: PluginConfig) -> None:
    config.stash[PLAN_KEY] = plan
    config.stash[CONFIG_KEY] = plugin_cfg
    config_any: Any = config
    config_any._ast_impact_plan = plan


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register CLI flags for `pytest-ast-impact`."""
    group = parser.getgroup("ast-impact", "AST-based regression test selection")
    group.addoption(
        "--impacted-only",
        action="store_true",
        default=False,
        help="Collect and run only tests impacted by changes in this git worktree.",
    )
    group.addoption(
        "--impact-base-ref",
        action="store",
        default=None,
        help="Git ref to compute git merge-base against (default: config base_ref or origin/main).",
    )
    group.addoption(
        "--impact-report",
        action="store",
        default=None,
        help="Write a JSON summary of changed files, selected tests, and fallback reasons.",
    )
    group.addoption(
        "--impact-explain",
        action="store_true",
        default=False,
        help="Print a concise terminal summary of selected tests or fallback reasons.",
    )
    group.addoption(
        "--impact-trace",
        action="store",
        default=None,
        help=(
            "Print the shortest dependency trace explaining why a specific test file was selected."
        ),
    )


def pytest_configure(config: pytest.Config) -> None:
    """Compute and stash the `ImpactPlan` once before test collection begins."""
    base_ref_override: str | None = config.getoption("--impact-base-ref")
    if not config.getoption("--impacted-only"):
        disabled_plan = ImpactPlan(
            mode="disabled",
            base_ref=base_ref_override or DEFAULT_BASE_REF,
        )
        _store_state(config, disabled_plan, PluginConfig())
        return

    plan, plugin_cfg, is_error_fallback = build_impact_plan(
        cwd=Path(config.rootpath),
        base_ref_override=base_ref_override,
    )
    _store_state(config, plan, plugin_cfg)

    if is_error_fallback and plan.fallback_reason:
        config.issue_config_time_warning(
            UserWarning(f"pytest-ast-impact falling back to full suite: {plan.fallback_reason}"),
            stacklevel=2,
        )


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skip unaffected `.py` test files before pytest parses or imports them."""
    plan = config.stash.get(PLAN_KEY, None)
    if plan is None or plan.mode != "filtered" or plan.selected_test_files is None:
        return None

    if collection_path.is_dir() or collection_path.name in {"conftest.py", "__init__.py"}:
        return None

    if (
        collection_path.suffix == ".py"
        and collection_path.resolve() not in plan.selected_test_files
    ):
        return True

    return None


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Record whether any tests were collected before `-k`/`-m` deselection."""
    config.stash[COLLECTED_BEFORE_DESELECTION_KEY] = bool(items)


def pytest_report_header(config: pytest.Config) -> list[str] | None:
    """Emit a concise status line in the pytest header when filtering is active."""
    plan = config.stash.get(PLAN_KEY, None)
    if plan is None or plan.mode == "disabled":
        return None

    if plan.mode == "filtered":
        selected_count = len(plan.selected_test_files or ())
        changed_count = len(plan.changed_files)
        return [
            f"ast-impact: filtered ({selected_count} test files from {changed_count} "
            f"changed files, base={plan.base_ref}, {plan.analysis_ms}ms)"
        ]

    return [f"ast-impact: full_fallback (reason: {plan.fallback_reason}, base={plan.base_ref})"]


def _normalize_trace_target(target: str) -> str:
    normalized = target.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _match_trace_targets(
    traces: Mapping[str, tuple[TraceStep, ...]],
    target: str,
) -> list[str]:
    norm = _normalize_trace_target(target)
    if norm in traces:
        return [norm]
    suffix = f"/{norm}"
    return sorted(key for key in traces if key == norm or key.endswith(suffix))


def pytest_terminal_summary(
    terminalreporter: Any,
    exitstatus: int,
    config: pytest.Config,
) -> None:
    """Print detailed impact explanation and/or provenance trace."""
    del exitstatus
    explain_enabled = bool(config.getoption("--impact-explain"))
    trace_target: str | None = config.getoption("--impact-trace")
    if not explain_enabled and not trace_target:
        return

    plan = config.stash.get(PLAN_KEY, None)
    if plan is None or plan.mode == "disabled":
        return

    if explain_enabled:
        terminalreporter.section("ast-impact explanation")
        terminalreporter.write_line(f"mode: {plan.mode}")
        terminalreporter.write_line(f"base_ref: {plan.base_ref}")
        if plan.worktree_root is not None:
            terminalreporter.write_line(f"worktree_root: {plan.worktree_root}")
        if plan.fallback_reason is not None:
            terminalreporter.write_line(f"fallback_reason: {plan.fallback_reason}")

        if plan.di is not None:
            terminalreporter.write_line(f"di_enabled: {plan.di.enabled}")
            if plan.di.enabled:
                adapters_str = ", ".join(plan.di.adapters) or "(none)"
                terminalreporter.write_line(f"di_adapters: {adapters_str}")
                terminalreporter.write_line(
                    f"di_bindings_file_loaded: {plan.di.bindings_file_loaded}"
                )
            if plan.di.traversed_edges:
                terminalreporter.write_line(f"di_edges_used ({len(plan.di.traversed_edges)}):")
                for edge_str in plan.di.traversed_edges:
                    terminalreporter.write_line(f"  - {edge_str}")

        changed = sorted(_relative_posix(p, plan.worktree_root) for p in plan.changed_files)
        terminalreporter.write_line(f"changed_files ({len(changed)}):")
        for rel in changed:
            terminalreporter.write_line(f"  - {rel}")

        if plan.selected_test_files is not None:
            selected = sorted(
                _relative_posix(p, plan.worktree_root) for p in plan.selected_test_files
            )
            terminalreporter.write_line(f"selected_test_files ({len(selected)}):")
            for rel in selected:
                terminalreporter.write_line(f"  - {rel}")

        if plan.top_hubs:
            terminalreporter.write_line("top_fanout_hubs:")
            for hub in plan.top_hubs:
                terminalreporter.write_line(f"  - {hub.node} (+{hub.count} tests)")

        if plan.unmatched_sync_configs:
            terminalreporter.write_line("diagnostics:")
            for note in format_unmatched_sync_config_notes(plan.unmatched_sync_configs):
                terminalreporter.write_line(f"  - {note}")

    if trace_target:
        terminalreporter.section("ast-impact trace")
        matched = _match_trace_targets(plan.traces, trace_target)
        if not matched:
            terminalreporter.write_line(f"{trace_target}: not selected")
            return
        for test_rel in matched:
            terminalreporter.write_line(f"{test_rel}:")
            steps = plan.traces[test_rel]
            if steps:
                terminalreporter.write_line(f"  {steps[0].source}")
                for step in steps:
                    detail = f" ({step.detail})" if step.detail else ""
                    terminalreporter.write_line(
                        f"    --[{step.edge_kind}]--> {step.target}{detail}"
                    )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Handle zero-impact exit status and write optional `--impact-report` JSON."""
    plan = session.config.stash.get(PLAN_KEY, None)
    plugin_cfg = session.config.stash.get(CONFIG_KEY, PluginConfig())
    if plan is None or plan.mode == "disabled":
        return

    collected_before_deselection = session.config.stash.get(COLLECTED_BEFORE_DESELECTION_KEY, False)
    if (
        plan.mode == "filtered"
        and exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED
        and plugin_cfg.empty_exit_zero
        and not collected_before_deselection
    ):
        session.exitstatus = pytest.ExitCode.OK

    report_path_opt: str | None = session.config.getoption("--impact-report")
    if report_path_opt:
        report_path = Path(report_path_opt)
        if not report_path.is_absolute():
            report_path = Path(session.config.invocation_params.dir) / report_path
        report_path.parent.mkdir(parents=True, exist_ok=True)
        payload = serialize_report(plan)
        report_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
