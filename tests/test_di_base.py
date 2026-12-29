from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

import pytest

from pytest_ast_impact import (
    AnalysisContext,
    ConfigError,
    DIAdapter,
    DIConfig,
    DIEdge,
    DIReportSummary,
    GeneratedBindings,
    ImpactPlan,
    ModuleInfo,
    PluginConfig,
    SelectionMode,
    __version__,
)
from pytest_ast_impact.di.base import (
    EdgeKind,
    resolve_dotted_to_module,
    resolve_symbol_to_module,
    unwrap_expr_name,
)


def _parse_expr(source: str) -> ast.expr:
    tree = ast.parse(source, mode="eval")
    return tree.body


def _make_module(
    module_name: str,
    source: str = "",
    symbol_imports: dict[str, str] | None = None,
) -> ModuleInfo:
    return ModuleInfo(
        path=Path(f"/repo/src/{module_name.replace('.', '/')}.py"),
        module_name=module_name,
        is_package=False,
        is_test=False,
        tree=ast.parse(source),
        symbol_imports=symbol_imports or {},
    )


def test_top_level_package_exports() -> None:
    assert AnalysisContext is not None
    assert ConfigError is not None
    assert DIAdapter is not None
    assert DIConfig is not None
    assert DIEdge is not None
    assert DIReportSummary is not None
    assert GeneratedBindings is not None
    assert ImpactPlan is not None
    assert ModuleInfo is not None
    assert PluginConfig is not None
    assert SelectionMode is not None
    assert isinstance(__version__, str)


def test_core_dataclasses_are_frozen_and_have_expected_defaults() -> None:
    mod = _make_module("app.core.ports")
    assert mod.module_name == "app.core.ports"
    assert mod.is_package is False
    assert mod.is_test is False

    edge = DIEdge(
        provider="app.repos.pg",
        consumer="app.core.ports",
        kind="subtype",
        adapter="subtype",
    )
    assert edge.detail == ""

    ctx = AnalysisContext(
        worktree_root=Path("/repo"),
        src_roots=(Path("/repo/src"),),
        test_roots=(Path("/repo/tests"),),
        modules={"app.core.ports": mod},
        modules_by_path={mod.path: mod},
        known_src_modules=frozenset({"app.core.ports"}),
        ignored_bases=frozenset({"object"}),
    )
    assert ctx.container_modules == ()

    bindings = GeneratedBindings()
    assert bindings.module_bindings == {}
    assert bindings.file_deps == {}

    with pytest.raises(AttributeError):
        edge.detail = "mutated"  # type: ignore[misc]


def test_di_adapter_protocol_structural_typing() -> None:
    class DummyAdapter:
        name = "dummy"

        def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
            edge_kind: EdgeKind = "di_binding"
            yield DIEdge(
                provider="app.impl",
                consumer="app.iface",
                kind=edge_kind,
                adapter=self.name,
                detail="dummy binding",
            )

    adapter: DIAdapter = DummyAdapter()
    ctx = AnalysisContext(
        worktree_root=Path("/repo"),
        src_roots=(),
        test_roots=(),
        modules={},
        modules_by_path={},
        known_src_modules=frozenset(),
        ignored_bases=frozenset(),
    )
    edges = list(adapter.extract_edges(ctx))
    assert len(edges) == 1
    assert edges[0].provider == "app.impl"
    assert edges[0].consumer == "app.iface"
    assert edges[0].kind == "di_binding"


@pytest.mark.parametrize(
    ("expr_src", "expected"),
    [
        ("UserRepo", "UserRepo"),
        ("ports.UserRepo", "ports.UserRepo"),
        ("app.core.ports.UserRepo", "app.core.ports.UserRepo"),
        ("ports.UserRepo[User]", "ports.UserRepo"),
        ("ports.UserRepo[User, int]", "ports.UserRepo"),
        ("Generic[T][U]", "Generic"),
        ("get_repo()", None),
        ("get_repo().UserRepo", None),
        ("42", None),
        ("a + b", None),
    ],
)
def test_unwrap_expr_name(expr_src: str, expected: str | None) -> None:
    assert unwrap_expr_name(_parse_expr(expr_src)) == expected


@pytest.mark.parametrize(
    ("dotted", "known", "expected"),
    [
        (
            "app.core.ports.UserRepo",
            frozenset({"app", "app.core", "app.core.ports"}),
            "app.core.ports",
        ),
        (
            "app.core.ports",
            frozenset({"app", "app.core", "app.core.ports"}),
            "app.core.ports",
        ),
        (
            "app.core.ports.UserRepo.Inner",
            frozenset({"app.core", "app.core.ports"}),
            "app.core.ports",
        ),
        (
            "typing.Protocol",
            frozenset({"app", "app.core.ports"}),
            None,
        ),
        (
            "",
            frozenset({"app"}),
            None,
        ),
    ],
)
def test_resolve_dotted_to_module(
    dotted: str,
    known: frozenset[str],
    expected: str | None,
) -> None:
    assert resolve_dotted_to_module(dotted, known) == expected


def test_resolve_symbol_to_module_via_direct_import() -> None:
    mod = _make_module(
        "app.repos.pg",
        symbol_imports={"UserRepo": "app.core.ports.UserRepo"},
    )
    known = frozenset({"app.core.ports", "app.repos.pg"})
    symbol, owner = resolve_symbol_to_module(_parse_expr("UserRepo"), mod, known)
    assert symbol == "app.core.ports.UserRepo"
    assert owner == "app.core.ports"


def test_resolve_symbol_to_module_via_module_alias_and_subscript() -> None:
    mod = _make_module(
        "app.repos.pg",
        symbol_imports={"ports": "app.core.ports"},
    )
    known = frozenset({"app.core.ports", "app.repos.pg"})
    symbol, owner = resolve_symbol_to_module(_parse_expr("ports.UserRepo[User]"), mod, known)
    assert symbol == "app.core.ports.UserRepo"
    assert owner == "app.core.ports"


def test_resolve_symbol_to_module_external_import_has_no_src_owner() -> None:
    mod = _make_module(
        "app.core.ports",
        symbol_imports={"Protocol": "typing.Protocol"},
    )
    known = frozenset({"app.core.ports"})
    symbol, owner = resolve_symbol_to_module(_parse_expr("Protocol"), mod, known)
    assert symbol == "typing.Protocol"
    assert owner is None


def test_resolve_symbol_to_module_local_definition_falls_back_to_module() -> None:
    mod = _make_module(
        "app.core.ports",
        source="class LocalBase:\n    pass\n",
    )
    known = frozenset({"app.core.ports"})
    symbol, owner = resolve_symbol_to_module(_parse_expr("LocalBase"), mod, known)
    assert symbol == "app.core.ports.LocalBase"
    assert owner == "app.core.ports"


def test_resolve_symbol_to_module_builtin_does_not_claim_local_owner() -> None:
    mod = _make_module("app.core.ports", source="class CustomError(Exception):\n    pass\n")
    known = frozenset({"app.core.ports"})
    symbol, owner = resolve_symbol_to_module(_parse_expr("Exception"), mod, known)
    assert symbol == "builtins.Exception"
    assert owner is None


def test_resolve_symbol_to_module_unwrappable_expr_returns_none_pair() -> None:
    mod = _make_module("app.core.ports")
    known = frozenset({"app.core.ports"})
    assert resolve_symbol_to_module(_parse_expr("factory()"), mod, known) == (None, None)
