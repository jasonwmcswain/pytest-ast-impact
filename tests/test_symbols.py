"""Unit tests for diff-hunk AST symbol mapping, intra-module symbol graphs, and subtype checks."""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from pytest_ast_impact.barrel import BarrelExports, extract_init_exports
from pytest_ast_impact.di.base import ModuleInfo
from pytest_ast_impact.graph import extract_symbol_imports
from pytest_ast_impact.symbols import (
    ModuleSymbolGraph,
    SymbolRef,
    build_module_symbol_graph,
    is_subtype_only_consumer,
    map_changed_lines_to_symbols,
)


def _parse(code: str) -> ast.Module:
    return ast.parse(textwrap.dedent(code).lstrip("\n"))


def _make_module_info(
    code: str,
    *,
    module_name: str,
    is_package: bool = False,
    is_test: bool = False,
    barrel_map: dict[str, BarrelExports] | None = None,
) -> ModuleInfo:
    tree = _parse(code)
    symbol_imports = extract_symbol_imports(
        tree,
        current_module=module_name,
        is_package=is_package,
    )
    return ModuleInfo(
        path=Path(f"src/{module_name.replace('.', '/')}.py"),
        module_name=module_name,
        is_package=is_package,
        is_test=is_test,
        tree=tree,
        symbol_imports=symbol_imports,
        barrel_map=barrel_map or {},
    )


class TestMapChangedLinesToSymbols:
    """Tests for `map_changed_lines_to_symbols`."""

    def test_none_or_empty_changed_lines_returns_none(self) -> None:
        tree = _parse(
            """
            def foo():
                return 1
            """
        )
        assert map_changed_lines_to_symbols(tree, None) is None
        assert map_changed_lines_to_symbols(tree, frozenset()) is None

    def test_non_module_ast_returns_none(self) -> None:
        expr_tree = ast.parse("1 + 2", mode="eval")
        assert map_changed_lines_to_symbols(expr_tree, frozenset({1})) is None

    def test_body_only_function_and_async_function_edit(self) -> None:
        tree = _parse(
            """
            def foo(x: int) -> int:
                y = x + 1
                return y

            async def bar() -> str:
                return "ok"
            """
        )
        assert map_changed_lines_to_symbols(tree, frozenset({2})) == frozenset({"foo"})
        assert map_changed_lines_to_symbols(tree, frozenset({6})) == frozenset({"bar"})
        assert map_changed_lines_to_symbols(tree, frozenset({2, 6})) == frozenset({"foo", "bar"})

    def test_body_only_class_method_edit(self) -> None:
        tree = _parse(
            """
            class DashboardDeps:
                default_timeout: int = 30

                def load(self) -> int:
                    return self.default_timeout

                async def refresh(self) -> None:
                    return None
            """
        )
        assert map_changed_lines_to_symbols(tree, frozenset({5})) == frozenset({"DashboardDeps"})
        assert map_changed_lines_to_symbols(tree, frozenset({8})) == frozenset({"DashboardDeps"})

    def test_single_line_function_def_returns_none(self) -> None:
        tree = _parse(
            """
            def foo(): return 1
            """
        )
        assert map_changed_lines_to_symbols(tree, frozenset({1})) is None

    def test_multiline_signature_edit_returns_none(self) -> None:
        tree = _parse(
            """
            def foo(
                a: int,
                b: str = "x",
            ) -> int:
                return a
            """
        )
        assert map_changed_lines_to_symbols(tree, frozenset({1})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({2})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({3})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({4})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({5})) == frozenset({"foo"})

    def test_decorator_edit_returns_none(self) -> None:
        tree = _parse(
            """
            @cache
            def foo() -> int:
                return 1

            @dataclass
            class Service:
                @property
                def value(self) -> int:
                    return 42
            """
        )
        assert map_changed_lines_to_symbols(tree, frozenset({1})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({2})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({3})) == frozenset({"foo"})
        assert map_changed_lines_to_symbols(tree, frozenset({5})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({6})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({7})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({8})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({9})) == frozenset({"Service"})

    def test_class_base_and_class_body_field_edit_returns_none(self) -> None:
        tree = _parse(
            """
            class JiraClient(
                TicketPort,
            ):
                kind = "jira"

                def fetch(self) -> str:
                    return self.kind
            """
        )
        assert map_changed_lines_to_symbols(tree, frozenset({1})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({2})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({3})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({4})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({7})) == frozenset({"JiraClient"})

    def test_module_level_edit_returns_none(self) -> None:
        tree = _parse(
            """
            import os

            CONSTANT = 1

            def foo() -> int:
                return CONSTANT
            """
        )
        assert map_changed_lines_to_symbols(tree, frozenset({1})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({3})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({3, 6})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({6})) == frozenset({"foo"})

    def test_pure_deletion_line_inside_body_vs_top_level(self) -> None:
        tree = _parse(
            """
            CONSTANT = 1

            def foo() -> int:
                a = 1
                b = 2
                return a + b
            """
        )
        # Deleting a line inside foo's body records a line inside [4, 6]
        assert map_changed_lines_to_symbols(tree, frozenset({5})) == frozenset({"foo"})
        # Deleting a line at top level (line 1 or blank line 2) returns None
        assert map_changed_lines_to_symbols(tree, frozenset({1})) is None
        assert map_changed_lines_to_symbols(tree, frozenset({2})) is None


class TestBuildModuleSymbolGraph:
    """Tests for `build_module_symbol_graph`."""

    def test_composition_root_narrows_to_consuming_functions(self) -> None:
        code = """
        from pkg.dashboard.deps import DashboardDeps
        from pkg.config import ConfigSource

        def _make_deps() -> DashboardDeps:
            return DashboardDeps()

        def build_container():
            deps = _make_deps()
            return deps

        def build_fastapi_app():
            return build_container()

        def build_config_source():
            return ConfigSource()
        """
        tree = _parse(code)
        known = frozenset(
            {
                "pkg",
                "pkg.dashboard",
                "pkg.dashboard.deps",
                "pkg.config",
                "pkg.composition.container",
            }
        )
        sym_imports = extract_symbol_imports(
            tree,
            current_module="pkg.composition.container",
            is_package=False,
        )
        graph: ModuleSymbolGraph = build_module_symbol_graph(
            tree=tree,
            current_module="pkg.composition.container",
            is_package=False,
            symbol_imports=sym_imports,
            barrel_map={},
            known_src_modules=known,
        )

        assert graph.module_name == "pkg.composition.container"
        assert graph.defined_symbols == frozenset(
            {"_make_deps", "build_container", "build_fastapi_app", "build_config_source"}
        )
        assert graph.top_level_refs == frozenset()

        deps_ref = SymbolRef(module="pkg.dashboard.deps", symbol="DashboardDeps", is_lazy=False)
        cfg_ref = SymbolRef(module="pkg.config", symbol="ConfigSource", is_lazy=False)

        assert deps_ref in graph.symbol_deps["_make_deps"]
        assert deps_ref in graph.symbol_deps["build_container"]
        assert deps_ref in graph.symbol_deps["build_fastapi_app"]
        assert deps_ref not in graph.symbol_deps["build_config_source"]
        assert cfg_ref in graph.symbol_deps["build_config_source"]

        # Inbound map includes re-export alias + sibling closure, not build_config_source or "*"
        inbound_deps = graph.inbound_symbol_map[("pkg.dashboard.deps", "DashboardDeps")]
        assert inbound_deps == frozenset(
            {"DashboardDeps", "_make_deps", "build_container", "build_fastapi_app"}
        )
        assert "*" not in inbound_deps
        assert "build_config_source" not in inbound_deps

        assert graph.imported_from_module == {
            "pkg.dashboard.deps": frozenset({"DashboardDeps"}),
            "pkg.config": frozenset({"ConfigSource"}),
        }

    def test_facade_reexport_preservation_and_barrel_resolution(self) -> None:
        init_tree = _parse(
            """
            from .core import InternalHelper as PublicHelper
            """
        )
        barrel_map = {"pkg": extract_init_exports(init_tree, "pkg")}
        known = frozenset({"pkg", "pkg.core", "pkg.other", "pkg.facade"})

        facade_code = """
        from pkg import PublicHelper as FacadeHelper
        from pkg.other import unrelated

        def local_caller():
            return FacadeHelper()
        """
        tree = _parse(facade_code)
        sym_imports = extract_symbol_imports(tree, current_module="pkg.facade", is_package=False)
        graph = build_module_symbol_graph(
            tree=tree,
            current_module="pkg.facade",
            is_package=False,
            symbol_imports=sym_imports,
            barrel_map=barrel_map,
            known_src_modules=known,
        )

        # Barrel resolves `from pkg import PublicHelper` -> ("pkg.core", "InternalHelper")
        assert graph.inbound_symbol_map[("pkg.core", "InternalHelper")] == frozenset(
            {"FacadeHelper", "local_caller"}
        )
        assert graph.inbound_symbol_map[("pkg.other", "unrelated")] == frozenset({"unrelated"})
        assert graph.imported_from_module["pkg.core"] == frozenset({"InternalHelper"})
        assert graph.imported_from_module["pkg.other"] == frozenset({"unrelated"})

    def test_lazy_imports_tracked_and_ignorable(self) -> None:
        code = """
        def run_serve():
            from pkg.composition.container import build_fastapi_app
            return build_fastapi_app()

        def run_worker():
            import pkg.worker as worker
            return worker.start()

        def dispatch():
            return run_serve()

        def format_version():
            return "0.4.0"
        """
        tree = _parse(code)
        known = frozenset(
            {
                "pkg",
                "pkg.composition.container",
                "pkg.worker",
                "pkg.cli.serve",
            }
        )
        sym_imports = extract_symbol_imports(tree, current_module="pkg.cli.serve", is_package=False)

        graph = build_module_symbol_graph(
            tree=tree,
            current_module="pkg.cli.serve",
            is_package=False,
            symbol_imports=sym_imports,
            barrel_map={},
            known_src_modules=known,
            ignore_lazy_imports=False,
        )

        lazy_app_ref = SymbolRef(
            module="pkg.composition.container",
            symbol="build_fastapi_app",
            is_lazy=True,
        )
        lazy_worker_mod_ref = SymbolRef(
            module="pkg.worker",
            symbol=None,
            is_lazy=True,
        )
        assert lazy_app_ref in graph.symbol_deps["run_serve"]
        assert lazy_app_ref in graph.symbol_deps["dispatch"]
        assert lazy_app_ref not in graph.symbol_deps["format_version"]
        assert lazy_worker_mod_ref in graph.symbol_deps["run_worker"]

        assert graph.inbound_symbol_map[("pkg.composition.container", "build_fastapi_app")] == (
            frozenset({"run_serve", "dispatch"})
        )
        assert "run_worker" in graph.inbound_symbol_map[("pkg.worker", None)]
        assert "format_version" not in graph.inbound_symbol_map[("pkg.worker", None)]
        assert graph.imported_from_module["pkg.composition.container"] == frozenset(
            {"build_fastapi_app"}
        )
        assert graph.imported_from_module["pkg.worker"] is None

        # With ignore_lazy_imports=True, lazy imports are completely skipped
        ignored_graph = build_module_symbol_graph(
            tree=tree,
            current_module="pkg.cli.serve",
            is_package=False,
            symbol_imports=sym_imports,
            barrel_map={},
            known_src_modules=known,
            ignore_lazy_imports=True,
        )
        assert ignored_graph.symbol_deps["run_serve"] == frozenset()
        assert ignored_graph.symbol_deps["run_worker"] == frozenset()
        assert ignored_graph.symbol_deps["dispatch"] == frozenset()
        assert ignored_graph.inbound_symbol_map == {}
        assert ignored_graph.imported_from_module == {}

    def test_top_level_executable_code_maps_to_star(self) -> None:
        code = """
        from pkg.core import load_defaults

        DEFAULTS = load_defaults()

        def unrelated():
            return 1
        """
        tree = _parse(code)
        known = frozenset({"pkg", "pkg.core", "pkg.consumer"})
        sym_imports = extract_symbol_imports(tree, current_module="pkg.consumer", is_package=False)
        graph = build_module_symbol_graph(
            tree=tree,
            current_module="pkg.consumer",
            is_package=False,
            symbol_imports=sym_imports,
            barrel_map={},
            known_src_modules=known,
        )
        ref = SymbolRef(module="pkg.core", symbol="load_defaults", is_lazy=False)
        assert ref in graph.top_level_refs
        assert "DEFAULTS" in graph.defined_symbols
        assert "*" in graph.inbound_symbol_map[("pkg.core", "load_defaults")]

    def test_imported_from_module_for_test_file_specific_vs_whole(self) -> None:
        known = frozenset({"pkg", "pkg.core", "pkg.utils", "pkg.star"})
        code = """
        from pkg.core import alpha, beta
        import pkg.utils
        from pkg.star import *

        def test_alpha():
            assert alpha() == 1
        """
        tree = _parse(code)
        sym_imports = extract_symbol_imports(tree, current_module="test_core", is_package=False)
        graph = build_module_symbol_graph(
            tree=tree,
            current_module="test_core",
            is_package=False,
            symbol_imports=sym_imports,
            barrel_map={},
            known_src_modules=known,
        )
        assert graph.imported_from_module["pkg.core"] == frozenset({"alpha", "beta"})
        assert graph.imported_from_module["pkg.utils"] is None
        assert graph.imported_from_module["pkg.star"] is None


class TestIsSubtypeOnlyConsumer:
    """Tests for `is_subtype_only_consumer`."""

    def test_pure_subclass_returns_true(self) -> None:
        known = frozenset({"pkg", "pkg.tickets", "pkg.tickets.protocols", "pkg.tickets.jira"})
        mod = _make_module_info(
            """
            from pkg.tickets.protocols import TicketPort

            class JiraClient(TicketPort):
                def fetch(self) -> str:
                    return "jira"
            """,
            module_name="pkg.tickets.jira",
        )
        assert is_subtype_only_consumer(mod.tree, "pkg.tickets.protocols", mod, known) is True

    def test_type_annotation_consumer_returns_false(self) -> None:
        known = frozenset({"pkg", "pkg.tickets", "pkg.tickets.protocols", "pkg.tickets.service"})
        mod = _make_module_info(
            """
            from pkg.tickets.protocols import TicketPort

            def handle(client: TicketPort) -> str:
                return client.fetch()
            """,
            module_name="pkg.tickets.service",
        )
        assert is_subtype_only_consumer(mod.tree, "pkg.tickets.protocols", mod, known) is False

    def test_test_module_always_returns_false(self) -> None:
        known = frozenset({"pkg", "pkg.tickets", "pkg.tickets.protocols"})
        mod = _make_module_info(
            """
            from pkg.tickets.protocols import TicketPort

            class FakeClient(TicketPort):
                def fetch(self) -> str:
                    return "fake"
            """,
            module_name="tests.test_tickets",
            is_test=True,
        )
        assert is_subtype_only_consumer(mod.tree, "pkg.tickets.protocols", mod, known) is False

    def test_subclass_plus_type_annotation_returns_false(self) -> None:
        known = frozenset({"pkg", "pkg.tickets", "pkg.tickets.protocols", "pkg.tickets.jira"})
        mod = _make_module_info(
            """
            from pkg.tickets.protocols import TicketPort

            class JiraClient(TicketPort):
                def wrap(self, other: TicketPort) -> str:
                    return other.fetch()
            """,
            module_name="pkg.tickets.jira",
        )
        assert is_subtype_only_consumer(mod.tree, "pkg.tickets.protocols", mod, known) is False

    def test_subclass_plus_isinstance_returns_false(self) -> None:
        known = frozenset({"pkg", "pkg.tickets", "pkg.tickets.protocols", "pkg.tickets.jira"})
        mod = _make_module_info(
            """
            from pkg.tickets.protocols import TicketPort

            class JiraClient(TicketPort):
                def check(self, obj: object) -> bool:
                    return isinstance(obj, TicketPort)
            """,
            module_name="pkg.tickets.jira",
        )
        assert is_subtype_only_consumer(mod.tree, "pkg.tickets.protocols", mod, known) is False

    def test_barrel_reexported_protocol_subtype_only(self) -> None:
        init_tree = _parse(
            """
            from .protocols import TicketPort
            """
        )
        barrel_map = {"pkg.tickets": extract_init_exports(init_tree, "pkg.tickets")}
        known = frozenset({"pkg", "pkg.tickets", "pkg.tickets.protocols", "pkg.tickets.linear"})
        mod = _make_module_info(
            """
            from pkg.tickets import TicketPort

            class LinearClient(TicketPort):
                def fetch(self) -> str:
                    return "linear"
            """,
            module_name="pkg.tickets.linear",
            barrel_map=barrel_map,
        )
        assert is_subtype_only_consumer(mod.tree, "pkg.tickets.protocols", mod, known) is True


def test_import_time_expressions_in_defaults_and_class_bodies_taint_top_level() -> None:
    source = (
        "from pkg.dep import compute_default, my_dec\n"
        "\n"
        "def func_with_default(x=compute_default()):\n"
        "    return x\n"
        "\n"
        "class MyClass:\n"
        "    VALUE = compute_default()\n"
        "\n"
        "    @my_dec\n"
        "    def method(self, y=compute_default()):\n"
        "        return y\n"
    )
    tree = ast.parse(source)
    known = frozenset({"pkg", "pkg.dep", "pkg.consumer"})
    sym_imports = {
        "compute_default": "pkg.dep.compute_default",
        "my_dec": "pkg.dep.my_dec",
    }
    graph = build_module_symbol_graph(
        tree,
        current_module="pkg.consumer",
        is_package=False,
        symbol_imports=sym_imports,
        barrel_map={},
        known_src_modules=known,
    )
    assert "*" in graph.inbound_symbol_map.get(("pkg.dep", "compute_default"), frozenset())
    assert "*" in graph.inbound_symbol_map.get(("pkg.dep", "my_dec"), frozenset())
