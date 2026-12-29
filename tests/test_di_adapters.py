from __future__ import annotations

import ast
from pathlib import Path

import pytest

from pytest_ast_impact.di.adapters import (
    DependencyInjectorAdapter,
    FastAPIAdapter,
    InjectorPunqAdapter,
    PytestPluginsAdapter,
    SubtypeAdapter,
)
from pytest_ast_impact.di.base import AnalysisContext, DIAdapter, DIEdge, ModuleInfo

WORKTREE = Path("/repo")


def _make_module(
    module_name: str,
    source: str = "",
    *,
    symbol_imports: dict[str, str] | None = None,
    is_test: bool = False,
    rel_path: str | None = None,
) -> ModuleInfo:
    if rel_path is not None:
        path = WORKTREE / rel_path
    elif is_test:
        path = WORKTREE / "tests" / f"{module_name.replace('.', '/')}.py"
    else:
        path = WORKTREE / "src" / f"{module_name.replace('.', '/')}.py"
    return ModuleInfo(
        path=path,
        module_name=module_name,
        is_package=path.name == "__init__.py",
        is_test=is_test,
        tree=ast.parse(source),
        symbol_imports=symbol_imports or {},
    )


def _make_ctx(
    *mods: ModuleInfo,
    extra_known_src: set[str] | None = None,
    ignored_bases: frozenset[str] = frozenset(),
    container_modules: tuple[str, ...] = (),
) -> AnalysisContext:
    modules: dict[str, ModuleInfo] = {}
    modules_by_path: dict[Path, ModuleInfo] = {}
    known_src: set[str] = set(extra_known_src or set())
    for mod in mods:
        modules_by_path[mod.path] = mod
        if mod.module_name:
            modules[mod.module_name] = mod
        if not mod.is_test and mod.module_name:
            known_src.add(mod.module_name)
    return AnalysisContext(
        worktree_root=WORKTREE,
        src_roots=(WORKTREE / "src",),
        test_roots=(WORKTREE / "tests",),
        modules=modules,
        modules_by_path=modules_by_path,
        known_src_modules=frozenset(known_src),
        ignored_bases=ignored_bases,
        container_modules=container_modules,
    )


def test_all_adapters_conform_to_protocol_and_names() -> None:
    adapters: list[DIAdapter] = [
        SubtypeAdapter(),
        FastAPIAdapter(),
        DependencyInjectorAdapter(),
        InjectorPunqAdapter(),
        PytestPluginsAdapter(),
    ]
    assert [a.name for a in adapters] == [
        "subtype",
        "fastapi",
        "dependency_injector",
        "injector_punq",
        "pytest_plugins",
    ]


# ---------------------------------------------------------------------------
# SubtypeAdapter
# ---------------------------------------------------------------------------


def test_subtype_adapter_direct_and_generic_attribute_base() -> None:
    ports = _make_module("app.core.ports", "class UserRepo:\n    pass\n")
    pg = _make_module(
        "app.repos.pg",
        "class PostgresRepo(ports.UserRepo[User]):\n    pass\n",
        symbol_imports={"ports": "app.core.ports", "User": "app.core.models.User"},
    )
    mem = _make_module(
        "app.repos.mem",
        "class InMemoryRepo(UserRepo, Protocol):\n    pass\n",
        symbol_imports={"UserRepo": "app.core.ports.UserRepo", "Protocol": "typing.Protocol"},
    )
    ctx = _make_ctx(ports, pg, mem)
    edges = list(SubtypeAdapter().extract_edges(ctx))

    assert edges == [
        DIEdge(
            provider="app.repos.pg",
            consumer="app.core.ports",
            kind="subtype",
            adapter="subtype",
            detail="PostgresRepo(app.core.ports.UserRepo)",
        ),
        DIEdge(
            provider="app.repos.mem",
            consumer="app.core.ports",
            kind="subtype",
            adapter="subtype",
            detail="InMemoryRepo(app.core.ports.UserRepo)",
        ),
    ]


@pytest.mark.parametrize(
    ("ignored", "should_emit"),
    [
        (frozenset({"app.core.models.BaseEntity"}), False),
        (frozenset({"app.core.models"}), False),
        (frozenset({"app.core"}), False),
        (frozenset({"BaseEntity"}), False),
        (frozenset({"app.cor"}), True),
        (frozenset({"OtherBase"}), True),
    ],
)
def test_subtype_adapter_ignored_bases_matching(
    ignored: frozenset[str],
    should_emit: bool,
) -> None:
    models = _make_module("app.core.models", "class BaseEntity:\n    pass\n")
    user = _make_module(
        "app.domain.user",
        "class User(BaseEntity):\n    pass\n",
        symbol_imports={"BaseEntity": "app.core.models.BaseEntity"},
    )
    ctx = _make_ctx(models, user, ignored_bases=ignored)
    edges = list(SubtypeAdapter().extract_edges(ctx))
    assert bool(edges) is should_emit


def test_subtype_adapter_skips_self_module_and_test_modules() -> None:
    ports = _make_module(
        "app.core.ports",
        "class Base:\n    pass\nclass Child(Base):\n    pass\n",
    )
    test_mod = _make_module(
        "tests.test_ports",
        "class FakeRepo(Base):\n    pass\n",
        symbol_imports={"Base": "app.core.ports.Base"},
        is_test=True,
    )
    ctx = _make_ctx(ports, test_mod)
    assert list(SubtypeAdapter().extract_edges(ctx)) == []


# ---------------------------------------------------------------------------
# FastAPIAdapter
# ---------------------------------------------------------------------------


def test_fastapi_adapter_dependency_overrides_in_src_and_test() -> None:
    deps = _make_module("app.auth.deps", "def get_user(): ...\n")
    mock = _make_module("app.auth.mock", "def get_mock_user(): ...\n")
    wiring = _make_module(
        "app.web.wiring",
        "app.dependency_overrides[get_user] = get_mock_user\n",
        symbol_imports={
            "get_user": "app.auth.deps.get_user",
            "get_mock_user": "app.auth.mock.get_mock_user",
        },
    )
    test_mod = _make_module(
        "tests.test_auth",
        "app.dependency_overrides[get_user] = lambda: None\n",
        symbol_imports={"get_user": "app.auth.deps.get_user"},
        is_test=True,
    )
    ctx = _make_ctx(deps, mock, wiring, test_mod)
    edges = list(FastAPIAdapter().extract_edges(ctx))

    assert (
        DIEdge(
            provider="app.auth.mock",
            consumer="app.auth.deps",
            kind="di_override",
            adapter="fastapi",
            detail="dependency_overrides[app.auth.deps.get_user] = app.auth.mock.get_mock_user",
        )
        in edges
    )
    assert (
        DIEdge(
            provider="app.auth.deps",
            consumer="app.web.wiring",
            kind="di_override",
            adapter="fastapi",
            detail="dependency_overrides[app.auth.deps.get_user] = app.auth.mock.get_mock_user",
        )
        in edges
    )
    assert any(
        e.provider == "app.auth.deps" and e.consumer == test_mod.path and e.kind == "di_override"
        for e in edges
    )


def test_fastapi_adapter_depends_and_security_including_annotated_and_alias() -> None:
    deps = _make_module("app.auth.deps", "def get_user(): ...\ndef get_admin(): ...\n")
    routes = _make_module(
        "app.web.routes",
        (
            "def list_items(\n"
            "    user: Annotated[User, Dep(get_user)],\n"
            "    admin = fastapi.Security(dependency=get_admin),\n"
            "    local = Depends(local_helper),\n"
            "):\n"
            "    pass\n"
            "def local_helper(): ...\n"
        ),
        symbol_imports={
            "Dep": "fastapi.Depends",
            "fastapi": "fastapi",
            "get_user": "app.auth.deps.get_user",
            "get_admin": "app.auth.deps.get_admin",
        },
    )
    test_mod = _make_module(
        "tests.test_routes",
        "x = Depends(get_user)\n",
        symbol_imports={"Depends": "fastapi.Depends", "get_user": "app.auth.deps.get_user"},
        is_test=True,
    )
    ctx = _make_ctx(deps, routes, test_mod)
    edges = list(FastAPIAdapter().extract_edges(ctx))

    assert (
        DIEdge(
            provider="app.auth.deps",
            consumer="app.web.routes",
            kind="di_binding",
            adapter="fastapi",
            detail="Depends(app.auth.deps.get_user)",
        )
        in edges
    )
    assert (
        DIEdge(
            provider="app.auth.deps",
            consumer="app.web.routes",
            kind="di_binding",
            adapter="fastapi",
            detail="Security(app.auth.deps.get_admin)",
        )
        in edges
    )
    assert (
        DIEdge(
            provider="app.auth.deps",
            consumer=test_mod.path,
            kind="di_binding",
            adapter="fastapi",
            detail="Depends(app.auth.deps.get_user)",
        )
        in edges
    )
    # local_helper is in app.web.routes itself — no self-edge
    assert not any(e.provider == "app.web.routes" and e.consumer == "app.web.routes" for e in edges)


# ---------------------------------------------------------------------------
# DependencyInjectorAdapter
# ---------------------------------------------------------------------------


def test_dependency_injector_providers() -> None:
    svc = _make_module("app.services.billing", "class BillingService:\n    pass\n")
    repo = _make_module("app.repos.sql", "class SqlRepo:\n    pass\n")
    container = _make_module(
        "app.containers",
        (
            "class AppContainer:\n"
            "    billing = providers.Singleton(BillingService)\n"
            "    repo = providers.Factory(provides=SqlRepo)\n"
            "    local = providers.Object(AppContainer)\n"
        ),
        symbol_imports={
            "providers": "dependency_injector.providers",
            "BillingService": "app.services.billing.BillingService",
            "SqlRepo": "app.repos.sql.SqlRepo",
        },
    )
    ctx = _make_ctx(svc, repo, container)
    edges = list(DependencyInjectorAdapter().extract_edges(ctx))

    assert (
        DIEdge(
            provider="app.services.billing",
            consumer="app.containers",
            kind="di_binding",
            adapter="dependency_injector",
            detail="Singleton(app.services.billing.BillingService)",
        )
        in edges
    )
    assert (
        DIEdge(
            provider="app.repos.sql",
            consumer="app.containers",
            kind="di_binding",
            adapter="dependency_injector",
            detail="Factory(app.repos.sql.SqlRepo)",
        )
        in edges
    )
    assert not any(e.provider == "app.containers" and e.consumer == "app.containers" for e in edges)


def test_dependency_injector_wire_modules_and_packages() -> None:
    views = _make_module("app.web.views", "")
    api = _make_module("app.web.api.v1", "")
    webhooks = _make_module("app.webhooks", "")
    containers = _make_module("app.containers", "class AppContainer:\n    pass\n")
    bootstrap = _make_module(
        "app.bootstrap",
        (
            "def init():\n"
            "    container = AppContainer()\n"
            "    container.wire(modules=[views, 'app.webhooks'])\n"
            "    AppContainer.wire(packages=['app.web'])\n"
        ),
        symbol_imports={
            "AppContainer": "app.containers.AppContainer",
            "views": "app.web.views",
        },
    )
    ctx = _make_ctx(views, api, webhooks, containers, bootstrap, extra_known_src={"app.web"})
    edges = list(DependencyInjectorAdapter().extract_edges(ctx))

    # Local `container` falls back to declaring module `app.bootstrap`
    assert any(
        e.provider == "app.bootstrap"
        and e.consumer == "app.web.views"
        and e.kind == "di_binding"
        and e.adapter == "dependency_injector"
        for e in edges
    )
    assert any(
        e.provider == "app.bootstrap" and e.consumer == "app.webhooks" and e.kind == "di_binding"
        for e in edges
    )
    # `AppContainer.wire(packages=['app.web'])` resolves container to `app.containers`
    # and matches `app.web`, `app.web.views`, `app.web.api.v1` — NOT `app.webhooks`
    wired_from_containers = {
        e.consumer for e in edges if e.provider == "app.containers" and e.kind == "di_binding"
    }
    assert wired_from_containers == {"app.web", "app.web.views", "app.web.api.v1"}


# ---------------------------------------------------------------------------
# InjectorPunqAdapter
# ---------------------------------------------------------------------------


def test_injector_punq_bind_multibind_and_register() -> None:
    ports = _make_module("app.core.ports", "class UserRepo:\n    pass\nclass Handler:\n    pass\n")
    pg = _make_module("app.repos.pg", "class PostgresRepo:\n    pass\ndef make_pg(): ...\n")
    email = _make_module("app.handlers.email", "class EmailHandler:\n    pass\n")
    wiring = _make_module(
        "app.wiring",
        (
            "binder.bind(UserRepo, to=PostgresRepo)\n"
            "binder.multibind(Handler, EmailHandler)\n"
            "container.register(UserRepo, factory=make_pg)\n"
            "container.register(UserRepo, instance=pg_inst)\n"
        ),
        symbol_imports={
            "UserRepo": "app.core.ports.UserRepo",
            "Handler": "app.core.ports.Handler",
            "PostgresRepo": "app.repos.pg.PostgresRepo",
            "make_pg": "app.repos.pg.make_pg",
            "EmailHandler": "app.handlers.email.EmailHandler",
        },
    )
    ctx = _make_ctx(ports, pg, email, wiring)
    edges = list(InjectorPunqAdapter().extract_edges(ctx))

    assert any(
        e.provider == "app.repos.pg"
        and e.consumer == "app.core.ports"
        and e.kind == "di_binding"
        and e.adapter == "injector_punq"
        for e in edges
    )
    assert any(
        e.provider == "app.handlers.email"
        and e.consumer == "app.core.ports"
        and e.kind == "di_binding"
        and e.adapter == "injector_punq"
        for e in edges
    )


def test_injector_punq_generic_calls_only_in_container_modules() -> None:
    ports = _make_module("app.core.ports", "class UserRepo:\n    pass\n")
    pg = _make_module("app.repos.pg", "class PostgresRepo:\n    pass\n")
    regular = _make_module(
        "app.other.mod",
        "provide(UserRepo, PostgresRepo)\nc.register_singleton(UserRepo, PostgresRepo)\n",
        symbol_imports={
            "UserRepo": "app.core.ports.UserRepo",
            "PostgresRepo": "app.repos.pg.PostgresRepo",
        },
        rel_path="src/app/other/mod.py",
    )
    container = _make_module(
        "app.bootstrap.di",
        "provide(UserRepo, PostgresRepo)\nc.register_singleton(UserRepo, PostgresRepo)\n",
        symbol_imports={
            "UserRepo": "app.core.ports.UserRepo",
            "PostgresRepo": "app.repos.pg.PostgresRepo",
        },
        rel_path="src/app/bootstrap/di.py",
    )

    # Without container_modules glob, neither module emits edges for generic calls
    ctx_none = _make_ctx(ports, pg, regular, container)
    assert list(InjectorPunqAdapter().extract_edges(ctx_none)) == []

    # With container_modules glob matching only app/bootstrap/*.py
    ctx_matched = _make_ctx(
        ports,
        pg,
        regular,
        container,
        container_modules=("src/app/bootstrap/*.py",),
    )
    edges = list(InjectorPunqAdapter().extract_edges(ctx_matched))
    assert len(edges) == 2
    assert all(
        e.provider == "app.repos.pg"
        and e.consumer == "app.core.ports"
        and e.kind == "di_binding"
        and e.adapter == "injector_punq"
        for e in edges
    )


# ---------------------------------------------------------------------------
# PytestPluginsAdapter
# ---------------------------------------------------------------------------


def test_pytest_plugins_adapter_string_list_tuple_and_annassign() -> None:
    conftest_str = _make_module(
        "tests.web.conftest",
        'pytest_plugins = "pkg.fixtures.db"\n',
        is_test=True,
        rel_path="tests/web/conftest.py",
    )
    conftest_list = _make_module(
        "tests.api.conftest",
        (
            'pytest_plugins = ["pkg.fixtures.auth", "pkg.fixtures.cache", 123]\n'
            "def helper():\n"
            '    pytest_plugins = "pkg.fixtures.ignored_local"\n'
        ),
        is_test=True,
        rel_path="tests/api/conftest.py",
    )
    test_ann = _make_module(
        "tests.test_billing",
        'pytest_plugins: tuple[str, ...] = ("pkg.fixtures.billing", "")\n',
        is_test=True,
        rel_path="tests/test_billing.py",
    )
    ctx = _make_ctx(conftest_str, conftest_list, test_ann)
    edges = list(PytestPluginsAdapter().extract_edges(ctx))

    assert edges == [
        DIEdge(
            provider="pkg.fixtures.db",
            consumer=conftest_str.path,
            kind="pytest_plugin",
            adapter="pytest_plugins",
            detail="pytest_plugins=pkg.fixtures.db",
        ),
        DIEdge(
            provider="pkg.fixtures.auth",
            consumer=conftest_list.path,
            kind="pytest_plugin",
            adapter="pytest_plugins",
            detail="pytest_plugins=pkg.fixtures.auth",
        ),
        DIEdge(
            provider="pkg.fixtures.cache",
            consumer=conftest_list.path,
            kind="pytest_plugin",
            adapter="pytest_plugins",
            detail="pytest_plugins=pkg.fixtures.cache",
        ),
        DIEdge(
            provider="pkg.fixtures.billing",
            consumer=test_ann.path,
            kind="pytest_plugin",
            adapter="pytest_plugins",
            detail="pytest_plugins=pkg.fixtures.billing",
        ),
    ]


def test_fastapi_adapter_same_module_override_skips_self_edge() -> None:
    deps = _make_module(
        "app.auth.deps",
        (
            "def get_user(): ...\n"
            "def get_alt_user(): ...\n"
            "app.dependency_overrides[get_user] = get_alt_user\n"
        ),
    )
    ctx = _make_ctx(deps)
    assert list(FastAPIAdapter().extract_edges(ctx)) == []


@pytest.mark.parametrize(
    "provider_name",
    [
        "Factory",
        "Singleton",
        "Callable",
        "Resource",
        "Object",
        "ThreadSafeSingleton",
        "AbstractFactory",
        "AbstractSingleton",
    ],
)
def test_dependency_injector_all_provider_kinds_and_positional_wire(provider_name: str) -> None:
    svc = _make_module("app.svc", "class Svc:\n    pass\n")
    views = _make_module("app.views", "")
    container = _make_module(
        "app.container",
        f"p = providers.{provider_name}(Svc)\nc.wire([views])\n",
        symbol_imports={"Svc": "app.svc.Svc", "views": "app.views"},
    )
    ctx = _make_ctx(svc, views, container)
    edges = list(DependencyInjectorAdapter().extract_edges(ctx))
    assert any(
        e.provider == "app.svc"
        and e.consumer == "app.container"
        and e.detail == f"{provider_name}(app.svc.Svc)"
        for e in edges
    )
    assert any(
        e.provider == "app.container" and e.consumer == "app.views" and e.kind == "di_binding"
        for e in edges
    )


def test_injector_punq_skips_unknown_and_same_module_bindings() -> None:
    ports = _make_module(
        "app.core.ports",
        (
            "class Iface:\n    pass\n"
            "class LocalImpl:\n    pass\n"
            "binder.bind(Iface, to=LocalImpl)\n"
            "binder.bind(Iface, to=ExternalImpl)\n"
            "container.register(ExternalIface, LocalImpl)\n"
        ),
        symbol_imports={
            "ExternalImpl": "thirdparty.Impl",
            "ExternalIface": "thirdparty.Iface",
        },
    )
    ctx = _make_ctx(ports)
    assert list(InjectorPunqAdapter().extract_edges(ctx)) == []
