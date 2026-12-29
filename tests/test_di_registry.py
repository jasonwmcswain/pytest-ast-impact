from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from pytest_ast_impact.config import ConfigError, DIConfig
from pytest_ast_impact.di import (
    BUILTIN_ADAPTERS,
    ENTRY_POINT_GROUP,
    DIAdapterError,
    collect_di_edges,
    discover_adapters,
    resolve_active_adapters,
)
from pytest_ast_impact.di.adapters import (
    DependencyInjectorAdapter,
    FastAPIAdapter,
    InjectorPunqAdapter,
    PytestPluginsAdapter,
    SubtypeAdapter,
)
from pytest_ast_impact.di.base import AnalysisContext, DIEdge


@dataclass
class _FakeEntryPoint:
    name: str
    value: Any = None
    load_error: Exception | None = None

    def load(self) -> Any:
        if self.load_error is not None:
            raise self.load_error
        return self.value


def _patch_entry_points(
    monkeypatch: pytest.MonkeyPatch,
    eps: list[_FakeEntryPoint],
) -> None:
    def _fake_entry_points(*, group: str) -> list[_FakeEntryPoint]:
        assert group == ENTRY_POINT_GROUP
        return eps

    monkeypatch.setattr("importlib.metadata.entry_points", _fake_entry_points)


def _empty_ctx() -> AnalysisContext:
    root = Path("/repo")
    return AnalysisContext(
        worktree_root=root,
        src_roots=(root / "src",),
        test_roots=(root / "tests",),
        modules={},
        modules_by_path={},
        known_src_modules=frozenset(),
        ignored_bases=frozenset(),
    )


class _SampleAdapter:
    name: str = "sample"

    def __init__(self, edges: list[DIEdge] | None = None) -> None:
        self._edges = edges or []

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        return list(self._edges)


class _CallableInstanceAdapter:
    name: str = "callable_inst"

    def __init__(self) -> None:
        self.called = False

    def __call__(self) -> None:
        self.called = True
        raise AssertionError("Callable adapter instance must not be invoked as a factory")

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        return ()


def test_constants_and_builtin_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ENTRY_POINT_GROUP == "pytest_ast_impact.di_adapters"
    assert issubclass(DIAdapterError, RuntimeError)
    assert list(BUILTIN_ADAPTERS.keys()) == [
        "subtype",
        "fastapi",
        "dependency_injector",
        "injector_punq",
        "pytest_plugins",
    ]

    _patch_entry_points(monkeypatch, [])
    registry = discover_adapters()
    assert list(registry.keys()) == [
        "subtype",
        "fastapi",
        "dependency_injector",
        "injector_punq",
        "pytest_plugins",
    ]
    assert isinstance(registry["subtype"], SubtypeAdapter)
    assert isinstance(registry["fastapi"], FastAPIAdapter)
    assert isinstance(registry["dependency_injector"], DependencyInjectorAdapter)
    assert isinstance(registry["injector_punq"], InjectorPunqAdapter)
    assert isinstance(registry["pytest_plugins"], PytestPluginsAdapter)


def test_discover_adapters_loads_class_factory_instance_and_callable_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ClassAdapter:
        name = "a_class"

        def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
            return ()

    def make_factory_adapter() -> _SampleAdapter:
        adapter = _SampleAdapter()
        adapter.name = "b_factory"
        return adapter

    instance_adapter = _SampleAdapter()
    instance_adapter.name = "c_instance"

    callable_instance = _CallableInstanceAdapter()
    callable_instance.name = "d_callable_inst"

    # Provide out of alphabetical order to verify deterministic sorting by ep.name.
    _patch_entry_points(
        monkeypatch,
        [
            _FakeEntryPoint(name="d_callable_inst", value=callable_instance),
            _FakeEntryPoint(name="b_factory", value=make_factory_adapter),
            _FakeEntryPoint(name="a_class", value=ClassAdapter),
            _FakeEntryPoint(name="c_instance", value=instance_adapter),
        ],
    )

    registry = discover_adapters()
    assert list(registry.keys()) == [
        "subtype",
        "fastapi",
        "dependency_injector",
        "injector_punq",
        "pytest_plugins",
        "a_class",
        "b_factory",
        "c_instance",
        "d_callable_inst",
    ]
    assert isinstance(registry["a_class"], ClassAdapter)
    assert isinstance(registry["b_factory"], _SampleAdapter)
    assert registry["c_instance"] is instance_adapter
    assert registry["d_callable_inst"] is callable_instance
    assert callable_instance.called is False


def test_discover_adapters_warns_on_name_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _SampleAdapter()
    adapter.name = "different_name"
    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="ep_name", value=adapter)])

    with caplog.at_level(logging.WARNING, logger="pytest_ast_impact.di"):
        registry = discover_adapters()

    assert registry["ep_name"] is adapter
    assert "different_name" not in registry
    assert any(
        "ep_name" in rec.message and "different_name" in rec.message for rec in caplog.records
    )


def test_discover_adapters_overrides_builtin_with_info_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    custom_subtype = _SampleAdapter()
    custom_subtype.name = "subtype"
    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="subtype", value=custom_subtype)])

    with caplog.at_level(logging.INFO, logger="pytest_ast_impact.di"):
        registry = discover_adapters()

    assert registry["subtype"] is custom_subtype
    assert any(rec.levelno == logging.INFO and "subtype" in rec.message for rec in caplog.records)


def test_discover_adapters_raises_on_load_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_entry_points(
        monkeypatch,
        [_FakeEntryPoint(name="broken_ep", load_error=ImportError("missing module"))],
    )

    with pytest.raises(
        DIAdapterError, match="DI adapter 'broken_ep' failed to load: missing module"
    ):
        discover_adapters()


def test_discover_adapters_raises_on_init_error_for_class_and_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingClass:
        name = "bad_cls"

        def __init__(self) -> None:
            raise ValueError("boom in init")

        def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
            return ()

    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="bad_cls", value=FailingClass)])
    with pytest.raises(
        DIAdapterError, match="DI adapter 'bad_cls' failed to initialize: boom in init"
    ):
        discover_adapters()

    def failing_factory() -> Any:
        raise RuntimeError("boom in factory")

    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="bad_factory", value=failing_factory)])
    with pytest.raises(
        DIAdapterError, match="DI adapter 'bad_factory' failed to initialize: boom in factory"
    ):
        discover_adapters()


def test_discover_adapters_raises_on_invalid_adapter_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NotAnAdapter:
        extract_edges = "not_callable"

    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="invalid_obj", value=NotAnAdapter())])
    with pytest.raises(
        DIAdapterError,
        match=r"DI adapter 'invalid_obj' is invalid: missing callable extract_edges\(\)",
    ):
        discover_adapters()

    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="bad_factory_ret", value=lambda: 123)])
    with pytest.raises(
        DIAdapterError,
        match=r"DI adapter 'bad_factory_ret' is invalid: missing callable extract_edges\(\)",
    ):
        discover_adapters()


def test_resolve_active_adapters_disabled_or_empty_skips_entry_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_if_called(*, group: str) -> Any:
        raise AssertionError("entry_points should not be queried when DI or adapters are disabled")

    monkeypatch.setattr("importlib.metadata.entry_points", _fail_if_called)

    assert resolve_active_adapters(DIConfig(enabled=False)) == []
    assert resolve_active_adapters(DIConfig(enabled=True, adapters=())) == []


def test_resolve_active_adapters_auto_includes_builtins_and_entry_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = _SampleAdapter()
    custom.name = "custom_ep"
    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="custom_ep", value=custom)])

    active = resolve_active_adapters(DIConfig(enabled=True, adapters=("auto",)))
    assert [a.name for a in active] == [
        "subtype",
        "fastapi",
        "dependency_injector",
        "injector_punq",
        "pytest_plugins",
        "custom_ep",
    ]
    assert active[-1] is custom


def test_resolve_active_adapters_explicit_list_preserves_order_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = _SampleAdapter()
    custom.name = "custom_ep"
    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="custom_ep", value=custom)])

    active = resolve_active_adapters(
        DIConfig(enabled=True, adapters=("custom_ep", "fastapi", "custom_ep", "subtype"))
    )
    assert [a.name for a in active] == ["custom_ep", "fastapi", "subtype"]
    assert active[0] is custom
    assert isinstance(active[1], FastAPIAdapter)
    assert isinstance(active[2], SubtypeAdapter)


def test_resolve_active_adapters_unknown_name_raises_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_entry_points(monkeypatch, [])

    with pytest.raises(
        ConfigError,
        match=(
            r"Unknown DI adapter 'nonexistent' in \[tool\.pytest_ast_impact\.di\]\.adapters\. "
            r"Available: dependency_injector, fastapi, injector_punq, pytest_plugins, subtype"
        ),
    ):
        resolve_active_adapters(DIConfig(enabled=True, adapters=("subtype", "nonexistent")))


def test_collect_di_edges_deduplicates_preserving_order() -> None:
    edge1 = DIEdge(provider="app.a", consumer="app.b", kind="di_binding", adapter="first")
    edge2 = DIEdge(provider="app.c", consumer="app.d", kind="subtype", adapter="second")
    edge3 = DIEdge(
        provider="app.e",
        consumer=Path("/repo/tests/test_e.py"),
        kind="pytest_plugin",
        adapter="second",
    )

    class GenAdapter:
        name = "second"

        def extract_edges(self, ctx: AnalysisContext) -> Iterator[DIEdge]:
            yield edge2
            yield edge1  # duplicate from first adapter
            yield edge3
            yield edge2  # duplicate within same adapter

    first = _SampleAdapter(edges=[edge1, edge1])
    first.name = "first"

    result = collect_di_edges(_empty_ctx(), [first, GenAdapter()])
    assert result == [edge1, edge2, edge3]
    assert collect_di_edges(_empty_ctx(), []) == []


def test_collect_di_edges_wraps_immediate_and_generator_exceptions() -> None:
    class ImmediateFailAdapter:
        name = "immediate_boom"

        def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
            raise RuntimeError("immediate failure")

    with pytest.raises(
        DIAdapterError, match="DI adapter 'immediate_boom' failed: immediate failure"
    ):
        collect_di_edges(_empty_ctx(), [ImmediateFailAdapter()])

    class GeneratorFailAdapter:
        name = "gen_boom"

        def extract_edges(self, ctx: AnalysisContext) -> Iterator[DIEdge]:
            yield DIEdge(provider="app.a", consumer="app.b", kind="di_binding", adapter="gen_boom")
            raise ValueError("mid-stream failure")

    with pytest.raises(DIAdapterError, match="DI adapter 'gen_boom' failed: mid-stream failure"):
        collect_di_edges(_empty_ctx(), [GeneratorFailAdapter()])


def test_collect_di_edges_rejects_non_di_edge_items() -> None:
    class BadYieldAdapter:
        name = "bad_yield"

        def extract_edges(self, ctx: AnalysisContext) -> Iterable[Any]:
            return ["not-a-di-edge"]

    with pytest.raises(DIAdapterError, match="DI adapter 'bad_yield' failed:"):
        collect_di_edges(_empty_ctx(), [BadYieldAdapter()])


def test_discover_adapters_wraps_failing_properties_in_di_adapter_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExplodingExtractEdges:
        @property
        def extract_edges(self) -> Any:
            raise RuntimeError("boom on extract_edges")

    _patch_entry_points(
        monkeypatch, [_FakeEntryPoint(name="exploding", value=ExplodingExtractEdges())]
    )
    with pytest.raises(DIAdapterError, match="exploding"):
        discover_adapters()

    class ExplodingName:
        @property
        def name(self) -> str:
            raise RuntimeError("boom on name")

        def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
            return ()

    _patch_entry_points(monkeypatch, [_FakeEntryPoint(name="bad_name", value=ExplodingName())])
    with pytest.raises(DIAdapterError, match="bad_name"):
        discover_adapters()
