from __future__ import annotations

import ast
import logging
from collections import Counter
from pathlib import Path

import pytest

import pytest_ast_impact.graph as graph_mod
from pytest_ast_impact.config import DIConfig, DIReportSummary, HubStat
from pytest_ast_impact.di.base import GeneratedBindings
from pytest_ast_impact.graph import (
    analyze_impact_graph,
    analyze_impact_graph_detailed,
    build_analysis_context,
    extract_symbol_imports,
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path.resolve()


def test_extract_symbol_imports_covers_absolute_relative_aliases_and_wildcards() -> None:
    src = "\n".join(
        [
            "import a.b.c",
            "import x.y.z as z_mod",
            "from pkg.core.ports import UserRepo, TokenService as TokSvc",
            "from pkg.core.misc import *",
            "from ..core.ports import RepoBase as Base",
            "from . import helper",
            "from ......too_far import nope",
        ]
    )
    tree = ast.parse(src)
    syms = extract_symbol_imports(tree, current_module="pkg.web.routes", is_package=False)

    assert syms["a"] == "a"
    assert syms["z_mod"] == "x.y.z"
    assert syms["UserRepo"] == "pkg.core.ports.UserRepo"
    assert syms["TokSvc"] == "pkg.core.ports.TokenService"
    assert syms["Base"] == "pkg.core.ports.RepoBase"
    assert syms["helper"] == "pkg.web.helper"
    assert "*" not in syms
    assert "nope" not in syms


def test_extract_symbol_imports_relative_in_package_init() -> None:
    tree = ast.parse("from . import sibling\nfrom .sub import Item as SubItem\n")
    syms = extract_symbol_imports(tree, current_module="pkg.core", is_package=True)

    assert syms["sibling"] == "pkg.core.sibling"
    assert syms["SubItem"] == "pkg.core.sub.Item"


def test_build_analysis_context_indexes_src_tests_and_root_conftest(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    ports_py = _write(src / "pkg" / "core" / "ports.py", "class UserRepo: pass\n")
    impl_py = _write(
        src / "pkg" / "repos" / "pg.py",
        "from pkg.core.ports import UserRepo as Repo\nclass PgRepo(Repo): pass\n",
    )
    test_py = _write(tests / "test_users.py", "from pkg.core.ports import UserRepo\n")
    root_conftest = _write(root / "conftest.py", "pytest_plugins = ['pkg.fixtures']\n")

    di_cfg = DIConfig(
        extra_ignored_bases=("pkg.core.CustomBase",),
        container_modules=("src/pkg/container.py",),
    )
    ctx = build_analysis_context(root, [src], [tests], di_cfg=di_cfg)

    assert ctx.worktree_root == root
    assert "pkg.core.ports" in ctx.known_src_modules
    assert "pkg.repos.pg" in ctx.known_src_modules
    assert ports_py in ctx.modules_by_path
    assert impl_py in ctx.modules_by_path
    assert test_py in ctx.modules_by_path
    assert root_conftest in ctx.modules_by_path
    assert ctx.modules["pkg.repos.pg"].symbol_imports["Repo"] == "pkg.core.ports.UserRepo"
    assert "pkg.core.CustomBase" in ctx.ignored_bases
    assert ctx.container_modules == ("src/pkg/container.py",)


def test_single_pass_ast_parsing_with_all_adapters_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    ports_py = _write(src / "pkg" / "ports.py", "class Repo: pass\n")
    impl_py = _write(
        src / "pkg" / "impl.py",
        "from pkg.ports import Repo\nclass PgRepo(Repo): pass\n",
    )
    container_py = _write(
        src / "pkg" / "container.py",
        (
            "from dependency_injector import containers, providers\n"
            "from pkg.impl import PgRepo\n"
            "class Container(containers.DeclarativeContainer):\n"
            "    repo = providers.Singleton(PgRepo)\n"
        ),
    )
    conftest_py = _write(tests / "conftest.py", "pytest_plugins = ['pkg.ports']\n")
    test_py = _write(tests / "test_app.py", "from pkg.ports import Repo\n")

    parse_counts: Counter[Path] = Counter()
    real_parse = graph_mod._parse_file

    def _counting_parse(file_path: Path) -> ast.AST | None:
        parse_counts[file_path.resolve()] += 1
        return real_parse(file_path)

    monkeypatch.setattr(graph_mod, "_parse_file", _counting_parse)

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({impl_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("auto",)),
    )

    assert test_py in affected
    assert summary is not None
    assert summary.enabled is True
    assert len(summary.adapters) >= 5
    for expected_file in (ports_py, impl_py, container_py, conftest_py, test_py):
        assert parse_counts[expected_file] == 1, (
            f"Expected single AST parse for {expected_file}, got {parse_counts[expected_file]}"
        )


def test_e2e_subtype_adapter_and_ignored_bases(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(
        src / "pkg" / "core" / "ports.py",
        "from typing import Protocol\nclass UserRepo(Protocol): pass\n",
    )
    _write(src / "pkg" / "core" / "base.py", "class BaseEntity: pass\n")
    pg_py = _write(
        src / "pkg" / "repos" / "postgres.py",
        "from pkg.core.ports import UserRepo\nclass PostgresRepo(UserRepo): pass\n",
    )
    entity_py = _write(
        src / "pkg" / "models" / "order.py",
        "from pkg.core.base import BaseEntity\nclass Order(BaseEntity): pass\n",
    )
    test_users = _write(
        tests / "services" / "test_users.py", "from pkg.core.ports import UserRepo\n"
    )
    test_base = _write(tests / "models" / "test_base.py", "from pkg.core.base import BaseEntity\n")
    _write(tests / "cli" / "test_cli.py", "def test_cli(): assert True\n")

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({pg_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",)),
    )
    assert affected == frozenset({test_users})
    assert summary is not None
    assert summary.edges_traversed >= 1
    assert any(
        "subtype: pkg.repos.postgres -> pkg.core.ports" in e for e in summary.traversed_edges
    )

    # Configured extra_ignored_bases prevents fan-out through BaseEntity
    affected_ignored, _ = analyze_impact_graph(
        changed_files=frozenset({entity_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(
            enabled=True,
            adapters=("subtype",),
            extra_ignored_bases=("pkg.core.base.BaseEntity",),
        ),
    )
    assert test_base not in affected_ignored


def test_e2e_fastapi_adapter_overrides_and_depends(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "deps.py", "def get_db(): return 'prod'\ndef get_user(): return 'u'\n")
    override_py = _write(src / "pkg" / "fake_deps.py", "def get_test_db(): return 'fake'\n")
    _write(
        src / "pkg" / "routes.py",
        (
            "from fastapi import Depends\n"
            "from pkg.deps import get_db, get_user\n"
            "def list_items(db=Depends(get_db), user=Depends(get_user)):\n"
            "    return db, user\n"
        ),
    )
    _write(
        src / "pkg" / "app_setup.py",
        (
            "from pkg.deps import get_db\n"
            "from pkg.fake_deps import get_test_db\n"
            "app.dependency_overrides[get_db] = get_test_db\n"
        ),
    )
    test_routes = _write(tests / "test_routes.py", "from pkg.routes import list_items\n")
    _write(tests / "test_other.py", "def test_other(): assert True\n")

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({override_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("fastapi",)),
    )
    assert affected == frozenset({test_routes})
    assert summary is not None
    assert any("fastapi:" in e for e in summary.traversed_edges)


def test_e2e_dependency_injector_adapter_providers_and_wire(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    svc_py = _write(src / "pkg" / "service.py", "class MyService: pass\n")
    _write(src / "pkg" / "consumer.py", "def handle(): return 1\n")
    _write(
        src / "pkg" / "container.py",
        (
            "from dependency_injector import containers, providers\n"
            "from pkg.service import MyService\n"
            "class AppContainer(containers.DeclarativeContainer):\n"
            "    svc = providers.Singleton(MyService)\n"
            "container = AppContainer()\n"
            "container.wire(modules=['pkg.consumer'])\n"
        ),
    )
    test_consumer = _write(tests / "test_consumer.py", "from pkg.consumer import handle\n")
    _write(tests / "test_unrelated.py", "def test_u(): assert True\n")

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({svc_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("dependency_injector",)),
    )
    assert affected == frozenset({test_consumer})
    assert summary is not None
    assert any("dependency_injector:" in e for e in summary.traversed_edges)


def test_e2e_injector_punq_adapter(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "iface.py", "class Mailer: pass\n")
    impl_py = _write(src / "pkg" / "smtp.py", "class SmtpMailer: pass\n")
    _write(
        src / "pkg" / "wiring.py",
        (
            "from pkg.iface import Mailer\n"
            "from pkg.smtp import SmtpMailer\n"
            "def configure(binder):\n"
            "    binder.bind(Mailer, to=SmtpMailer)\n"
        ),
    )
    test_mailer = _write(tests / "test_mailer.py", "from pkg.iface import Mailer\n")
    _write(tests / "test_unrelated.py", "def test_u(): assert True\n")

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({impl_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("injector_punq",)),
    )
    assert affected == frozenset({test_mailer})
    assert summary is not None
    assert any("injector_punq: pkg.smtp -> pkg.iface" in e for e in summary.traversed_edges)


def test_e2e_pytest_plugins_in_conftest_propagates_to_subtree(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    fixture_py = _write(src / "pkg" / "fixtures" / "db.py", "def db_fixture(): return 'db'\n")
    _write(tests / "web" / "conftest.py", "pytest_plugins = ['pkg.fixtures.db']\n")
    web_test = _write(
        tests / "web" / "test_users.py", "def test_u(db_fixture): assert db_fixture\n"
    )
    nested_web_test = _write(
        tests / "web" / "api" / "test_orders.py", "def test_o(db_fixture): assert db_fixture\n"
    )
    _write(tests / "cli" / "test_cli.py", "def test_cli(): assert True\n")

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({fixture_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("pytest_plugins",)),
    )
    assert affected == frozenset({web_test, nested_web_test})
    assert summary is not None
    assert any("pytest_plugins: pkg.fixtures.db ->" in e for e in summary.traversed_edges)


def test_two_cycle_di_and_import_edges_terminate_cleanly(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    # interface imports impl (normal import edge: impl -> interface in reverse graph)
    # AND impl subclasses interface (subtype DI edge: impl -> interface, plus import edge:
    # interface -> impl)
    _write(
        src / "pkg" / "iface.py",
        "from pkg import impl\nclass BasePort: pass\n",
    )
    impl_py = _write(
        src / "pkg" / "impl.py",
        "from pkg.iface import BasePort\nclass ConcretePort(BasePort): pass\n",
    )
    test_iface = _write(tests / "test_iface.py", "from pkg.iface import BasePort\n")

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({impl_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",)),
    )
    assert affected == frozenset({test_iface})
    assert summary is not None
    assert summary.edges_traversed == 1


def test_max_fanout_warn_logs_warning_without_dropping_edges(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    provider_py = _write(src / "pkg" / "provider.py", "X = 1\n")
    _write(src / "pkg" / "c1.py", "A = 1\n")
    _write(src / "pkg" / "c2.py", "B = 2\n")
    _write(src / "pkg" / "c3.py", "C = 3\n")
    t1 = _write(tests / "test_c1.py", "import pkg.c1\n")
    t2 = _write(tests / "test_c2.py", "import pkg.c2\n")
    t3 = _write(tests / "test_c3.py", "import pkg.c3\n")

    bindings = GeneratedBindings(
        module_bindings={"pkg.provider": ("pkg.c1", "pkg.c2", "pkg.c3")},
    )

    with caplog.at_level(logging.WARNING):
        affected, summary = analyze_impact_graph(
            changed_files=frozenset({provider_py}),
            worktree_root=root,
            src_roots=[src],
            test_roots=[tests],
            di_cfg=DIConfig(enabled=True, adapters=(), max_fanout_warn=2),
            generated_bindings=bindings,
            bindings_file_loaded=True,
        )

    # All 3 edges must still be traversed (no dropped edges)
    assert affected == frozenset({t1, t2, t3})
    assert summary is not None
    assert summary.edges_indexed == 3
    assert summary.edges_traversed == 3
    assert any(
        "pkg.provider" in rec.message and "max_fanout_warn" in rec.message for rec in caplog.records
    )

    # max_fanout_warn=0 disables the warning
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        affected_unlimited, _ = analyze_impact_graph(
            changed_files=frozenset({provider_py}),
            worktree_root=root,
            src_roots=[src],
            test_roots=[tests],
            di_cfg=DIConfig(enabled=True, adapters=(), max_fanout_warn=0),
            generated_bindings=bindings,
            bindings_file_loaded=True,
        )
    assert affected_unlimited == frozenset({t1, t2, t3})
    assert not any("max_fanout_warn" in rec.message for rec in caplog.records)


def test_generated_bindings_module_bindings_and_file_deps(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    plugin_py = _write(src / "pkg" / "plugins" / "billing.py", "def run(): return 'ok'\n")
    _write(src / "pkg" / "loader.py", "def load(): return None\n")
    _write(src / "pkg" / "repos" / "postgres.py", "class Pg: pass\n")
    cfg_yaml = _write(root / "config" / "services.yaml", "repo: pkg.repos.postgres\n")
    direct_json = _write(root / "config" / "direct.json", "{}\n")

    test_loader = _write(tests / "test_loader.py", "from pkg.loader import load\n")
    test_repo = _write(tests / "test_repo.py", "from pkg.repos.postgres import Pg\n")
    test_direct = _write(tests / "test_direct.py", "def test_d(): assert True\n")
    _write(tests / "test_unrelated.py", "def test_u(): assert True\n")

    bindings = GeneratedBindings(
        module_bindings={"pkg.plugins.billing": ("pkg.loader",)},
        file_deps={
            "config/services.yaml": ("pkg.repos.postgres",),
            "config/*.json": ("tests/test_direct.py",),
        },
    )

    # 1. module_bindings edge from dynamically loaded plugin
    affected_plugin, summary_plugin = analyze_impact_graph(
        changed_files=frozenset({plugin_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=()),
        generated_bindings=bindings,
        bindings_file_loaded=True,
    )
    assert affected_plugin == frozenset({test_loader})
    assert summary_plugin is not None
    assert summary_plugin.bindings_file_loaded is True
    assert summary_plugin.edges_indexed == 1
    assert summary_plugin.edges_traversed == 1
    assert "bindings_file: pkg.plugins.billing -> pkg.loader" in summary_plugin.traversed_edges

    # 2. file_deps seeding BFS from a changed non-Python config file
    affected_yaml, _ = analyze_impact_graph(
        changed_files=frozenset({cfg_yaml}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=()),
        generated_bindings=bindings,
        bindings_file_loaded=True,
    )
    assert affected_yaml == frozenset({test_repo})

    # 3. file_deps targeting a test file directly
    affected_json, _ = analyze_impact_graph(
        changed_files=frozenset({direct_json}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=()),
        generated_bindings=bindings,
        bindings_file_loaded=True,
    )
    assert affected_json == frozenset({test_direct})


def test_di_disabled_skips_adapters_and_generated_bindings(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "ports.py", "class UserRepo: pass\n")
    pg_py = _write(
        src / "pkg" / "pg.py",
        "from pkg.ports import UserRepo\nclass PgRepo(UserRepo): pass\n",
    )
    cfg_yaml = _write(root / "config" / "services.yaml", "repo: pkg.ports\n")
    _write(tests / "test_users.py", "from pkg.ports import UserRepo\n")

    bindings = GeneratedBindings(
        module_bindings={"pkg.pg": ("pkg.ports",)},
        file_deps={"config/services.yaml": ("pkg.ports",)},
    )

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({pg_py, cfg_yaml}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=False),
        generated_bindings=bindings,
        bindings_file_loaded=True,
    )

    assert affected == frozenset()
    assert summary == DIReportSummary(
        enabled=False,
        adapters=(),
        bindings_file_loaded=False,
        edges_indexed=0,
        edges_traversed=0,
        traversed_edges=(),
    )

    # di_cfg=None returns summary=None
    affected_none, summary_none = analyze_impact_graph(
        changed_files=frozenset({pg_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=None,
    )
    assert affected_none == frozenset()
    assert summary_none is None


def test_nameless_third_party_adapter_does_not_crash_analyze_impact_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"
    a_py = _write(src / "pkg" / "a.py", "X = 1\n")
    _write(tests / "test_a.py", "import pkg.a\n")

    class NamelessAdapter:
        def extract_edges(self, ctx: object) -> list[object]:
            del ctx
            return []

    class _FakeEP:
        name = "nameless"

        def load(self) -> object:
            return NamelessAdapter()

    monkeypatch.setattr("importlib.metadata.entry_points", lambda *, group: [_FakeEP()])

    _, summary = analyze_impact_graph(
        changed_files=frozenset({a_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("nameless",)),
    )
    assert summary is not None
    assert summary.adapters == ("NamelessAdapter",)


def test_max_fanout_warn_triggers_for_broad_subtype_base_class(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "app" / "core" / "base.py", "class BaseEntity:\n    pass\n")
    m0 = _write(
        src / "app" / "models" / "m0.py",
        "from app.core.base import BaseEntity\nclass M0(BaseEntity): pass\n",
    )
    for idx in range(1, 5):
        _write(
            src / "app" / "models" / f"m{idx}.py",
            f"from app.core.base import BaseEntity\nclass M{idx}(BaseEntity): pass\n",
        )
    _write(tests / "test_base.py", "from app.core.base import BaseEntity\n")

    with caplog.at_level(logging.WARNING):
        analyze_impact_graph(
            changed_files=frozenset({m0}),
            worktree_root=root,
            src_roots=[src],
            test_roots=[tests],
            di_cfg=DIConfig(enabled=True, adapters=("subtype",), max_fanout_warn=3),
        )

    assert any(
        "app.core.base" in rec.message and "subtype" in rec.message for rec in caplog.records
    )


def test_barrel_imported_subtype_adapter_recall_and_single_pass_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 5 (DI): Barrel-imported interfaces resolve to concrete module in a single AST pass."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    pkg_init = _write(
        src / "pkg" / "__init__.py",
        "from pkg.ports import UserRepo\nfrom pkg.other import OtherThing\n",
    )
    ports_init = _write(src / "pkg" / "ports" / "__init__.py", "from .repo import UserRepo\n")
    repo_py = _write(
        src / "pkg" / "ports" / "repo.py",
        "from typing import Protocol\nclass UserRepo(Protocol): pass\n",
    )
    other_py = _write(src / "pkg" / "other.py", "class OtherThing: pass\n")
    pg_py = _write(
        src / "pkg" / "repos" / "pg.py",
        "from pkg import UserRepo\nclass PgUserRepo(UserRepo): pass\n",
    )
    test_users = _write(tests / "test_users.py", "from pkg import UserRepo\n")
    test_other = _write(tests / "test_other.py", "from pkg import OtherThing\n")

    # Verify build_analysis_context rewrites barrel symbol_imports to concrete owning module
    ctx = build_analysis_context(root, [src], [tests], di_cfg=DIConfig(enabled=True))
    assert ctx.modules["pkg.repos.pg"].symbol_imports["UserRepo"] == "pkg.ports.repo.UserRepo"

    # Verify SubtypeAdapter traverses barrel-imported interface with single-pass AST parsing
    parse_counts: Counter[Path] = Counter()
    real_parse = graph_mod._parse_file

    def _counting_parse(file_path: Path) -> ast.AST | None:
        parse_counts[file_path.resolve()] += 1
        return real_parse(file_path)

    monkeypatch.setattr(graph_mod, "_parse_file", _counting_parse)

    affected, summary = analyze_impact_graph(
        changed_files=frozenset({pg_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",)),
    )

    assert affected == frozenset({test_users})
    assert test_other not in affected
    assert summary is not None
    assert any(
        "subtype: pkg.repos.pg -> pkg.ports.repo" in edge for edge in summary.traversed_edges
    )
    for expected_file in (pkg_init, ports_init, repo_py, other_py, pg_py, test_users, test_other):
        assert parse_counts[expected_file] == 1, (
            f"Expected single AST parse for {expected_file}, got {parse_counts[expected_file]}"
        )


def test_package_attribute_barrel_di_recall(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    _write(src / "pkg" / "ports" / "repo.py", "class UserRepo:\n    pass\n")
    _write(src / "pkg" / "ports" / "__init__.py", "from .repo import UserRepo\n")
    pg_py = _write(
        src / "pkg" / "adapters" / "pg.py",
        "from pkg import ports\n\nclass PgUserRepo(ports.UserRepo):\n    pass\n",
    )
    test_users = _write(
        tests / "test_users.py",
        "from pkg.ports import UserRepo\n\ndef test_u(): assert UserRepo\n",
    )

    affected, _ = analyze_impact_graph(
        changed_files=frozenset({pg_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",)),
    )
    assert affected == frozenset({test_users})


def test_direct_only_subtype_prevents_composition_root_collapse(tmp_path: Path) -> None:
    """AC 1: Transitive visit to container with UnconfiguredTicket(TicketPort) must not collapse."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    _write(src / "pkg" / "tickets" / "__init__.py", "")
    _write(
        src / "pkg" / "tickets" / "protocols.py",
        (
            "from typing import Protocol\n"
            "class TicketPort(Protocol):\n"
            "    def fetch(self) -> str: ...\n"
        ),
    )
    jira_py = _write(
        src / "pkg" / "tickets" / "jira.py",
        (
            "from pkg.tickets.protocols import TicketPort\n"  # line 1
            "class JiraClient(TicketPort):\n"  # line 2
            "    def fetch(self) -> str:\n"  # line 3
            "        return 'jira'\n"  # line 4
            "\n"  # line 5
            "class UnrelatedHelper:\n"  # line 6
            "    def noop(self) -> int:\n"  # line 7
            "        return 0\n"  # line 8
        ),
    )
    _write(src / "pkg" / "dashboard" / "__init__.py", "")
    deps_py = _write(src / "pkg" / "dashboard" / "deps.py", "class DashboardDeps:\n    pass\n")
    _write(src / "pkg" / "composition" / "__init__.py", "")
    _write(
        src / "pkg" / "composition" / "container.py",
        (
            "from pkg.dashboard.deps import DashboardDeps\n"
            "from pkg.tickets.protocols import TicketPort\n"
            "\n"
            "class UnconfiguredTicket(TicketPort):\n"
            "    def fetch(self) -> str:\n"
            "        return 'none'\n"
            "\n"
            "def build_dashboard():\n"
            "    return DashboardDeps()\n"
        ),
    )

    test_dashboard = _write(
        tests / "test_dashboard.py", "from pkg.composition.container import build_dashboard\n"
    )
    test_ticket_consumer = _write(
        tests / "test_ticket_consumer.py", "from pkg.tickets.protocols import TicketPort\n"
    )
    _write(tests / "test_jira.py", "from pkg.tickets.jira import JiraClient\n")

    # Default subtype_propagation="direct": editing deps.py must not fire container->protocols.
    direct_res = analyze_impact_graph_detailed(
        changed_files=frozenset({deps_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",)),
    )
    assert direct_res.affected_tests == frozenset({test_dashboard})
    assert direct_res.di_summary is not None
    assert direct_res.di_summary.edges_traversed == 0

    # subtype_propagation="transitive" without container_modules fires container->protocols.
    transitive_res = analyze_impact_graph_detailed(
        changed_files=frozenset({deps_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(
            enabled=True,
            adapters=("subtype",),
            subtype_propagation="transitive",
        ),
    )
    assert transitive_res.affected_tests == frozenset({test_dashboard, test_ticket_consumer})

    # subtype_propagation="transitive" WITH container_modules skips non-directly-edited container.
    container_guarded = analyze_impact_graph_detailed(
        changed_files=frozenset({deps_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(
            enabled=True,
            adapters=("subtype",),
            subtype_propagation="transitive",
            container_modules=("src/pkg/composition/container.py",),
        ),
    )
    assert container_guarded.affected_tests == frozenset({test_dashboard})

    # subtype_propagation="off" never fires subtype edges even on direct impl edit.
    off_res = analyze_impact_graph_detailed(
        changed_files=frozenset({jira_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",), subtype_propagation="off"),
    )
    assert test_ticket_consumer not in off_res.affected_tests

    # Direct mode + symbol diff: editing UnrelatedHelper.noop (line 8) skips JiraClient->TicketPort.
    unrelated_cls_edit = analyze_impact_graph_detailed(
        changed_files=frozenset({jira_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",)),
        changed_lines={jira_py: frozenset({8})},
        symbol_level_diff=True,
    )
    assert test_ticket_consumer not in unrelated_cls_edit.affected_tests

    # Direct mode + symbol diff: editing JiraClient.fetch (line 4) fires JiraClient->TicketPort.
    jira_cls_edit = analyze_impact_graph_detailed(
        changed_files=frozenset({jira_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",)),
        changed_lines={jira_py: frozenset({4})},
        symbol_level_diff=True,
    )
    assert test_ticket_consumer in jira_cls_edit.affected_tests


def test_anti_boomerang_sibling_subtype_pruning_and_di_hub_stats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 2 & AC 6: JiraClient->TicketPort selects consumers without boomeranging to Linear."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    _write(src / "pkg" / "tickets" / "__init__.py", "")
    protocols_py = _write(
        src / "pkg" / "tickets" / "protocols.py",
        (
            "from typing import Protocol\n"
            "class TicketPort(Protocol):\n"
            "    def fetch(self) -> str: ...\n"
        ),
    )
    jira_py = _write(
        src / "pkg" / "tickets" / "jira.py",
        (
            "from pkg.tickets.protocols import TicketPort\n"
            "class JiraClient(TicketPort):\n"
            "    def fetch(self) -> str:\n"
            "        return 'jira'\n"
        ),
    )
    linear_py = _write(
        src / "pkg" / "tickets" / "linear.py",
        (
            "from pkg.tickets.protocols import TicketPort\n"
            "class LinearClient(TicketPort):\n"
            "    def fetch(self) -> str:\n"
            "        return 'linear'\n"
        ),
    )
    _write(src / "pkg" / "services" / "__init__.py", "")
    triage_py = _write(
        src / "pkg" / "services" / "triage.py",
        (
            "from pkg.tickets.protocols import TicketPort\n"
            "def triage(port: TicketPort) -> str:\n"
            "    return port.fetch()\n"
        ),
    )

    test_consumer = _write(
        tests / "test_ticket_consumer.py", "from pkg.tickets.protocols import TicketPort\n"
    )
    test_triage = _write(tests / "test_triage.py", "from pkg.services.triage import triage\n")
    test_linear = _write(tests / "test_linear.py", "from pkg.tickets.linear import LinearClient\n")

    parse_counts: Counter[Path] = Counter()
    real_parse = graph_mod._parse_file

    def _counting_parse(file_path: Path) -> ast.AST | None:
        parse_counts[file_path.resolve()] += 1
        return real_parse(file_path)

    monkeypatch.setattr(graph_mod, "_parse_file", _counting_parse)

    # Default prune_sibling_subtypes=True: selects consumer & triage, skips sibling LinearClient.
    pruned = analyze_impact_graph_detailed(
        changed_files=frozenset({jira_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",), prune_sibling_subtypes=True),
        changed_lines={jira_py: frozenset({4})},
        symbol_level_diff=True,
    )
    assert pruned.affected_tests == frozenset({test_consumer, test_triage})
    assert test_linear not in pruned.affected_tests

    # Verify DI hub appears in top_hubs and traces contain the subtype hop.
    assert HubStat(node="subtype:pkg.tickets.protocols", count=2, edge_kind="subtype") in (
        pruned.top_hubs
    )
    assert pruned.traces["tests/test_ticket_consumer.py"][0].edge_kind == "subtype"

    # Verify single-pass AST parsing is preserved even with symbol_level_diff + DI enabled.
    for path in (
        protocols_py,
        jira_py,
        linear_py,
        triage_py,
        test_consumer,
        test_triage,
        test_linear,
    ):
        assert parse_counts[path] == 1

    # Opting out (prune_sibling_subtypes=False) boomerangs into LinearClient.
    unpruned = analyze_impact_graph_detailed(
        changed_files=frozenset({jira_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",), prune_sibling_subtypes=False),
    )
    assert test_linear in unpruned.affected_tests

    # Directly editing protocols.py too upgrades it out of via_subtype_only -> selects test_linear.
    both_edited = analyze_impact_graph_detailed(
        changed_files=frozenset({jira_py, protocols_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        di_cfg=DIConfig(enabled=True, adapters=("subtype",), prune_sibling_subtypes=True),
    )
    assert test_linear in both_edited.affected_tests
