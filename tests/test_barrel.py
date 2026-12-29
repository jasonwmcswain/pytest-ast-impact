"""Unit tests for barrel __init__.py side-effect detection and export resolution."""

from __future__ import annotations

import ast
import sys
import textwrap

import pytest

from pytest_ast_impact.barrel import (
    BarrelExports,
    extract_init_exports,
    has_init_side_effects,
    resolve_barrel_target,
)


def _parse(code: str) -> ast.Module:
    return ast.parse(textwrap.dedent(code))


# ---------------------------------------------------------------------------
# has_init_side_effects
# ---------------------------------------------------------------------------


class TestHasInitSideEffects:
    def test_empty_init_is_pure(self) -> None:
        assert has_init_side_effects(_parse("")) is False

    def test_docstring_imports_and_all_are_pure(self) -> None:
        tree = _parse(
            '''
            """Package docstring."""

            from __future__ import annotations

            import os
            from .cli import main
            from pkg.composition import build_container

            __version__ = "0.3.0"
            __all__ = ["main", "build_container"]
            '''
        )
        assert has_init_side_effects(tree) is False

    def test_defs_classes_pass_and_type_checking_are_pure(self) -> None:
        tree = _parse(
            """
            from typing import TYPE_CHECKING
            import typing

            if TYPE_CHECKING:
                from .heavy import HeavyDep

            if typing.TYPE_CHECKING:
                from .other import OtherDep

            def helper() -> int:
                return 1

            async def async_helper() -> None:
                pass

            class Marker:
                pass

            pass
            """
        )
        assert has_init_side_effects(tree) is False

    def test_pure_assignments_and_annotations_are_pure(self) -> None:
        tree = _parse(
            """
            from .sub import Exported

            ALIAS = Exported
            VERSION_TUPLE: tuple[int, int, int] = (0, 3, 0)
            MAPPING: dict[str, list[int] | None] = {"a": [1, 2], "b": None}
            FLAGS = {1, 2, 3}
            NEG = -1
            COMBINED = "v" + "1"
            DECL_ONLY: str
            ATTR_REF = Exported.attr
            SUB_REF = MAPPING["a"]
            """
        )
        assert has_init_side_effects(tree) is False

    @pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 type statement requires 3.12+")
    def test_type_alias_statement_is_pure(self) -> None:
        tree = _parse("type UserId = int\n")
        assert has_init_side_effects(tree) is False

    def test_top_level_call_has_side_effects(self) -> None:
        tree = _parse(
            """
            from .plugins import register_plugins

            register_plugins()
            """
        )
        assert has_init_side_effects(tree) is True

    def test_assignment_with_call_has_side_effects(self) -> None:
        tree = _parse(
            """
            import logging

            logger = logging.getLogger(__name__)
            """
        )
        assert has_init_side_effects(tree) is True

    def test_ann_assign_with_call_has_side_effects(self) -> None:
        tree = _parse(
            """
            from .builder import build

            INSTANCE: object = build()
            """
        )
        assert has_init_side_effects(tree) is True

    def test_attribute_mutation_assign_has_side_effects(self) -> None:
        tree = _parse(
            """
            from . import config

            config.DEBUG = True
            """
        )
        assert has_init_side_effects(tree) is True

    def test_aug_assign_has_side_effects(self) -> None:
        tree = _parse(
            """
            __all__ = ["a"]
            __all__ += ["b"]
            """
        )
        assert has_init_side_effects(tree) is True

    def test_loops_with_try_if_have_side_effects(self) -> None:
        for snippet in [
            "for x in [1, 2]:\n    pass\n",
            "while False:\n    pass\n",
            "with open('x') as f:\n    pass\n",
            "try:\n    import optional\nexcept ImportError:\n    optional = None\n",
            "if True:\n    x = 1\n",
        ]:
            assert has_init_side_effects(_parse(snippet)) is True, snippet

    def test_type_checking_else_branch_with_call_has_side_effects(self) -> None:
        tree = _parse(
            """
            from typing import TYPE_CHECKING

            if TYPE_CHECKING:
                from .a import A
            else:
                init_runtime()
            """
        )
        assert has_init_side_effects(tree) is True

    def test_non_module_ast_is_conservative(self) -> None:
        expr = ast.parse("1 + 1", mode="eval")
        assert has_init_side_effects(expr) is True


# ---------------------------------------------------------------------------
# extract_init_exports
# ---------------------------------------------------------------------------


class TestExtractInitExports:
    def test_absolute_and_relative_imports(self) -> None:
        tree = _parse(
            '''
            """Barrel init."""

            from pkg.composition.container import build_container
            from .cli.main import main as cli_main
            from . import utils
            from . import helpers as h
            import pkg.legacy as legacy_mod
            import pkg.other.deep
            '''
        )
        exports = extract_init_exports(tree, "pkg")
        assert isinstance(exports, BarrelExports)
        assert exports.package_module == "pkg"
        assert exports.has_side_effects is False
        assert exports.has_star_import is False
        assert exports.reexports == {
            "build_container": "pkg.composition.container.build_container",
            "cli_main": "pkg.cli.main.main",
            "utils": "pkg.utils",
            "h": "pkg.helpers",
            "legacy_mod": "pkg.legacy",
            "pkg": "pkg",
        }
        assert exports.local_defs == frozenset()

    def test_parent_relative_imports_in_subpackage_init(self) -> None:
        tree = _parse(
            """
            from ..shared import SharedThing
            from .. import sibling as sib
            from .impl import LocalImpl
            """
        )
        exports = extract_init_exports(tree, "pkg.sub")
        assert exports.reexports == {
            "SharedThing": "pkg.shared.SharedThing",
            "sib": "pkg.sibling",
            "LocalImpl": "pkg.sub.impl.LocalImpl",
        }

    def test_star_import_sets_flag(self) -> None:
        tree = _parse(
            """
            from .core import *
            from .extra import Keep
            """
        )
        exports = extract_init_exports(tree, "pkg")
        assert exports.has_star_import is True
        assert exports.reexports == {"Keep": "pkg.extra.Keep"}

    def test_local_defs_exclude_all_and_simple_import_aliases(self) -> None:
        tree = _parse(
            """
            from .impl import Service

            ServiceAlias = Service
            TypedAlias: type = Service
            __all__ = ["Service", "ServiceAlias", "local_fn", "LocalCls", "VERSION"]

            VERSION = "1.0.0"
            COUNT: int = 42

            def local_fn() -> None:
                from .hidden import not_exported
                inner = not_exported

            async def async_local() -> None:
                pass

            class LocalCls:
                pass
            """
        )
        exports = extract_init_exports(tree, "pkg")
        assert exports.reexports["Service"] == "pkg.impl.Service"
        assert exports.reexports["ServiceAlias"] == "pkg.impl.Service"
        assert exports.reexports["TypedAlias"] == "pkg.impl.Service"
        assert "not_exported" not in exports.reexports
        assert exports.local_defs == frozenset(
            {"VERSION", "COUNT", "local_fn", "async_local", "LocalCls"}
        )

    def test_type_checking_and_try_blocks_collect_reexports(self) -> None:
        tree = _parse(
            """
            from typing import TYPE_CHECKING

            if TYPE_CHECKING:
                from .types import MyType

            try:
                from .fast import FastImpl as Impl
            except ImportError:
                from .slow import SlowImpl as Impl
            """
        )
        exports = extract_init_exports(tree, "pkg")
        assert exports.has_side_effects is True
        assert exports.reexports["MyType"] == "pkg.types.MyType"
        assert "Impl" in exports.reexports


# ---------------------------------------------------------------------------
# resolve_barrel_target
# ---------------------------------------------------------------------------


class TestResolveBarrelTarget:
    def test_single_hop_reexport(self) -> None:
        known = frozenset({"pkg", "pkg.cli.main", "pkg.composition.container"})
        barrel_map = {
            "pkg": extract_init_exports(
                _parse(
                    """
                    from .cli.main import main
                    from .composition.container import build_container
                    """
                ),
                "pkg",
            )
        }
        assert resolve_barrel_target("pkg", "main", barrel_map, known) == "pkg.cli.main"
        assert (
            resolve_barrel_target("pkg", "build_container", barrel_map, known)
            == "pkg.composition.container"
        )

    def test_direct_submodule_takes_precedence(self) -> None:
        known = frozenset({"pkg", "pkg.utils"})
        barrel_map = {"pkg": extract_init_exports(_parse(""), "pkg")}
        assert resolve_barrel_target("pkg", "utils", barrel_map, known) == "pkg.utils"

    def test_multi_hop_barrel_resolution(self) -> None:
        known = frozenset({"pkg", "pkg.sub", "pkg.sub.impl"})
        barrel_map = {
            "pkg": extract_init_exports(_parse("from .sub import Thing\n"), "pkg"),
            "pkg.sub": extract_init_exports(_parse("from .impl import Thing\n"), "pkg.sub"),
        }
        assert resolve_barrel_target("pkg", "Thing", barrel_map, known) == "pkg.sub.impl"

    def test_multi_hop_to_local_def_in_subpackage(self) -> None:
        known = frozenset({"pkg", "pkg.sub"})
        barrel_map = {
            "pkg": extract_init_exports(_parse("from .sub import SubLocal\n"), "pkg"),
            "pkg.sub": extract_init_exports(_parse("def SubLocal(): pass\n"), "pkg.sub"),
        }
        assert resolve_barrel_target("pkg", "SubLocal", barrel_map, known) == "pkg.sub"

    def test_local_def_in_root_barrel_returns_none(self) -> None:
        known = frozenset({"pkg", "pkg.sub"})
        barrel_map = {
            "pkg": extract_init_exports(_parse("VERSION = '0.3.0'\ndef helper(): pass\n"), "pkg")
        }
        assert resolve_barrel_target("pkg", "VERSION", barrel_map, known) is None
        assert resolve_barrel_target("pkg", "helper", barrel_map, known) is None

    def test_cyclic_reexports_return_none_without_recursion_error(self) -> None:
        known = frozenset({"pkg", "pkg.a", "pkg.b"})
        barrel_map = {
            "pkg.a": extract_init_exports(_parse("from pkg.b import Loop\n"), "pkg.a"),
            "pkg.b": extract_init_exports(_parse("from pkg.a import Loop\n"), "pkg.b"),
        }
        assert resolve_barrel_target("pkg.a", "Loop", barrel_map, known) is None

    def test_self_cyclic_reexport_returns_none(self) -> None:
        known = frozenset({"pkg"})
        barrel_map = {
            "pkg": extract_init_exports(_parse("from pkg import SelfLoop\n"), "pkg"),
        }
        assert resolve_barrel_target("pkg", "SelfLoop", barrel_map, known) is None

    def test_unresolvable_or_star_imported_symbol_returns_none(self) -> None:
        known = frozenset({"pkg", "pkg.sub"})
        barrel_map = {
            "pkg": extract_init_exports(_parse("from .sub import *\n"), "pkg"),
        }
        assert resolve_barrel_target("pkg", "UnknownSym", barrel_map, known) is None

    def test_external_reexport_not_in_known_src_returns_none(self) -> None:
        known = frozenset({"pkg"})
        barrel_map = {
            "pkg": extract_init_exports(_parse("from pathlib import Path\n"), "pkg"),
        }
        assert resolve_barrel_target("pkg", "Path", barrel_map, known) is None

    def test_missing_package_in_barrel_map_returns_none(self) -> None:
        known = frozenset({"pkg"})
        assert resolve_barrel_target("pkg", "Anything", {}, known) is None

    def test_reexport_and_local_def_shadow_submodule_name(self) -> None:
        known = frozenset({"pkg", "pkg.config", "pkg.core", "pkg.core.settings"})
        reexport_map = {
            "pkg": extract_init_exports(
                _parse("from pkg.core.settings import config\n"),
                "pkg",
            ),
        }
        assert resolve_barrel_target("pkg", "config", reexport_map, known) == "pkg.core.settings"

        local_def_map = {
            "pkg": extract_init_exports(_parse("def config():\n    return {}\n"), "pkg"),
        }
        assert resolve_barrel_target("pkg", "config", local_def_map, known) is None
