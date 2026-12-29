from __future__ import annotations

import logging
from pathlib import Path

import pytest

from pytest_ast_impact.config import BoundariesConfig, HubStat, TraceStep
from pytest_ast_impact.graph import (
    analyze_impact_graph_detailed,
    extract_imports,
    find_affected_test_files,
    path_to_module,
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path.resolve()


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("pkg/core/auth.py", "pkg.core.auth"),
        ("pkg/core/__init__.py", "pkg.core"),
        ("__init__.py", ""),
        ("standalone.py", "standalone"),
    ],
)
def test_path_to_module(tmp_path: Path, rel: str, expected: str) -> None:
    src_root = tmp_path / "src"
    assert path_to_module(src_root / rel, src_root) == expected


def test_direct_and_transitive_selection_ignores_unrelated_tests(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    _write(src / "pkg" / "core" / "__init__.py", "")
    a_py = _write(src / "pkg" / "core" / "a.py", "def get_val(): return 1\n")
    _write(src / "pkg" / "web" / "__init__.py", "")
    _write(src / "pkg" / "web" / "b.py", "from pkg.core.a import get_val\n")
    _write(src / "pkg" / "cli" / "__init__.py", "")
    _write(src / "pkg" / "cli" / "c.py", "def run(): return 0\n")

    test_b = _write(tests / "web" / "test_b.py", "import pkg.web.b\n")
    _write(tests / "cli" / "test_c.py", "import pkg.cli.c\n")

    affected = find_affected_test_files(
        changed_files=frozenset({a_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected == frozenset({test_b})


def test_from_pkg_import_submod_precision_vs_init_change(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    core_init = _write(src / "pkg" / "core" / "__init__.py", "")
    a_py = _write(src / "pkg" / "core" / "a.py", "X = 1\n")
    _write(src / "pkg" / "core" / "other.py", "Y = 2\n")

    test_a = _write(tests / "core" / "test_a.py", "from pkg.core import a\n")
    test_other = _write(tests / "core" / "test_other.py", "from pkg.core import other\n")

    # Editing a.py selects test_a only, not test_other
    affected_a = find_affected_test_files(
        changed_files=frozenset({a_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected_a == frozenset({test_a})

    # Editing pkg/core/__init__.py affects both consumers of pkg.core.*
    affected_init = find_affected_test_files(
        changed_files=frozenset({core_init}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected_init == frozenset({test_a, test_other})


def test_relative_imports_in_module_and_init(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    _write(src / "pkg" / "core" / "__init__.py", "from . import sibling\n")
    a_py = _write(src / "pkg" / "core" / "a.py", "VAL = 1\n")
    sibling_py = _write(src / "pkg" / "core" / "sibling.py", "SIB = 2\n")
    _write(src / "pkg" / "web" / "__init__.py", "")
    _write(src / "pkg" / "web" / "b.py", "from ..core import a\n")

    test_b = _write(tests / "web" / "test_b.py", "from pkg.web import b\n")
    test_core_pkg = _write(tests / "core" / "test_pkg.py", "import pkg.core\n")

    # Relative `from ..core import a` in pkg.web.b resolves to pkg.core.a
    assert find_affected_test_files(
        changed_files=frozenset({a_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    ) == frozenset({test_b})

    # Relative `from . import sibling` in pkg/core/__init__.py resolves to pkg.core.sibling.
    # By default (strict_init_ancestors=False), pkg.web.b (`from ..core import a`) is pruned
    # from pkg.core because pkg/core/__init__.py has no top-level side effects.
    assert find_affected_test_files(
        changed_files=frozenset({sibling_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    ) == frozenset({test_core_pkg})

    # Opting into strict_init_ancestors=True restores unconditional parent-package propagation.
    assert find_affected_test_files(
        changed_files=frozenset({sibling_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        strict_init_ancestors=True,
    ) == frozenset({test_core_pkg, test_b})


def test_over_relative_import_does_not_crash(tmp_path: Path) -> None:
    bad_rel = _write(tmp_path / "mod.py", "from .....too_high import foo\n")
    imports = extract_imports(bad_rel, current_module="pkg.mod", is_package=False)
    assert isinstance(imports, set)


def test_circular_imports_terminate_cleanly(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    a_py = _write(src / "pkg" / "a.py", "import pkg.b\n")
    _write(src / "pkg" / "b.py", "import pkg.a\n")
    test_b = _write(tests / "test_b.py", "import pkg.b\n")

    affected = find_affected_test_files(
        changed_files=frozenset({a_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected == frozenset({test_b})


def test_deleted_source_module_still_selects_dependent_tests(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    deleted_a = (src / "pkg" / "core" / "a.py").resolve(strict=False)
    test_a = _write(tests / "core" / "test_a.py", "from pkg.core import a\n")

    affected = find_affected_test_files(
        changed_files=frozenset({deleted_a}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected == frozenset({test_a})


def test_shared_test_helper_propagates_to_importing_tests(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    auth_py = _write(src / "pkg" / "auth.py", "def login(): return True\n")
    helper_py = _write(tests / "helpers.py", "from pkg.auth import login\n")
    test_web = _write(tests / "web" / "test_login.py", "from tests.helpers import login\n")

    # Changing src/pkg/auth.py reaches tests/helpers.py -> tests/web/test_login.py
    affected_from_src = find_affected_test_files(
        changed_files=frozenset({auth_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert test_web in affected_from_src

    # Editing tests/helpers.py directly also selects tests/web/test_login.py
    affected_from_helper = find_affected_test_files(
        changed_files=frozenset({helper_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert test_web in affected_from_helper


def test_syntax_error_and_invalid_utf8_log_warning_without_crashing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad_syntax = _write(tmp_path / "broken.py", "def broken(:\n")
    bad_bytes = tmp_path / "binary.py"
    bad_bytes.write_bytes(b"\xff\xfe\x00\x80")

    with caplog.at_level(logging.WARNING):
        assert extract_imports(bad_syntax) == set()
        assert extract_imports(bad_bytes) == set()

    assert len(caplog.records) >= 2


def test_conftest_importing_changed_src_propagates_to_subtree_and_root(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    db_py = _write(src / "pkg" / "core" / "db.py", "def connect(): return 'ok'\n")
    auth_py = _write(src / "pkg" / "core" / "auth.py", "def token(): return 't'\n")

    # Subdirectory conftest imports db; test uses fixture without importing db
    _write(tests / "web" / "conftest.py", "from pkg.core.db import connect\n")
    web_test = _write(tests / "web" / "test_users.py", "def test_u(db): assert db\n")
    nested_web_test = _write(
        tests / "web" / "sub" / "test_nested.py", "def test_n(db): assert db\n"
    )
    cli_test = _write(tests / "cli" / "test_cli.py", "def test_c(): assert True\n")

    # Root conftest imports auth
    _write(root / "conftest.py", "from pkg.core.auth import token\n")

    affected_db = find_affected_test_files(
        changed_files=frozenset({db_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected_db == frozenset({web_test, nested_web_test})

    affected_auth = find_affected_test_files(
        changed_files=frozenset({auth_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected_auth == frozenset({web_test, nested_web_test, cli_test})


def test_overlapping_src_and_test_roots_and_pruned_venv(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    a_py = _write(src / "pkg" / "a.py", "X = 1\n")
    test_a = _write(tests / "test_a.py", "from pkg import a\n")
    # Vendored file inside .venv should never be indexed or selected
    _write(root / ".venv" / "lib" / "test_vendored.py", "from pkg import a\n")

    # Overlapping case: test_roots=["."], src_roots=["src"]
    affected_overlap = find_affected_test_files(
        changed_files=frozenset({a_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[root],
    )
    assert affected_overlap == frozenset({test_a})

    # Flat layout case: src_roots=["."], test_roots=["tests"]
    flat_mod = _write(root / "flat_pkg" / "mod.py", "Y = 2\n")
    _write(tests / "helpers.py", "from flat_pkg import mod\n")
    flat_test = _write(tests / "test_flat.py", "from helpers import mod\n")
    affected_flat = find_affected_test_files(
        changed_files=frozenset({flat_mod}),
        worktree_root=root,
        src_roots=[root],
        test_roots=[tests],
    )
    assert flat_test in affected_flat


def test_extract_imports_handles_utf8_bom_pep263_and_null_bytes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bom_file = tmp_path / "bom.py"
    bom_file.write_bytes(b"\xef\xbb\xbfimport pkg.bom_mod\n")
    assert "pkg.bom_mod" in extract_imports(bom_file)

    latin1_file = tmp_path / "latin1.py"
    latin1_file.write_bytes(b"# -*- coding: latin-1 -*-\n# caf\xe9\nimport pkg.latin_mod\n")
    assert "pkg.latin_mod" in extract_imports(latin1_file)

    null_file = tmp_path / "null_bytes.py"
    null_file.write_bytes(b"import pkg.a\x00\n")
    with caplog.at_level(logging.WARNING):
        assert extract_imports(null_file) == set()
    assert len(caplog.records) >= 1


def test_barrel_and_ancestor_pruning_stagerail_scenario(tmp_path: Path) -> None:
    """AC 1 & AC 4: Barrel re-exports isolate domains; strict_init_ancestors opts back in."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    pkg_init = _write(
        src / "pkg" / "__init__.py",
        (
            '"""Package barrel."""\n'
            "from pkg.cli.main import main\n"
            "from pkg.composition.container import build_container\n"
            '__all__ = ["main", "build_container"]\n'
        ),
    )
    _write(src / "pkg" / "cli" / "__init__.py", "")
    validate_py = _write(src / "pkg" / "cli" / "validate.py", "def validate(): return True\n")
    _write(
        src / "pkg" / "cli" / "main.py",
        "from pkg.cli.validate import validate\ndef main(): return validate()\n",
    )
    _write(src / "pkg" / "composition" / "__init__.py", "")
    _write(src / "pkg" / "composition" / "container.py", "def build_container(): return {}\n")
    _write(src / "pkg" / "orchestration" / "__init__.py", "")
    _write(src / "pkg" / "orchestration" / "engine.py", "class Engine: pass\n")

    test_cli = _write(tests / "cli" / "test_cli.py", "from pkg.cli.main import main\n")
    test_pkg_main = _write(tests / "cli" / "test_pkg_main.py", "from pkg import main\n")
    test_pkg_mod = _write(tests / "cli" / "test_pkg_mod.py", "import pkg\n")
    test_container = _write(
        tests / "core" / "test_container.py", "from pkg import build_container\n"
    )
    test_engine = _write(
        tests / "orchestration" / "test_engine.py",
        "from pkg.orchestration.engine import Engine\n",
    )

    # Default: editing cli/validate.py selects CLI tests + `from pkg import main` + `import pkg`,
    # while ignoring unrelated `from pkg import build_container` and `pkg.orchestration.engine`.
    affected = find_affected_test_files(
        changed_files=frozenset({validate_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected == frozenset({test_cli, test_pkg_main, test_pkg_mod})

    # AC 4: strict_init_ancestors=True restores unconditional parent-package propagation.
    affected_strict = find_affected_test_files(
        changed_files=frozenset({validate_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        strict_init_ancestors=True,
    )
    assert affected_strict == frozenset(
        {test_cli, test_pkg_main, test_pkg_mod, test_container, test_engine}
    )

    # AC 2: directly editing pkg/__init__.py invalidates ALL consumers of pkg and pkg.*.
    affected_direct_init = find_affected_test_files(
        changed_files=frozenset({pkg_init}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected_direct_init == frozenset(
        {test_cli, test_pkg_main, test_pkg_mod, test_container, test_engine}
    )


def test_side_effect_init_propagates_to_all_package_consumers(tmp_path: Path) -> None:
    """AC 3: Top-level executable side effects in __init__.py preserve ancestor propagation."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(
        src / "pkg" / "__init__.py",
        "from pkg.registry import register_all\nregister_all()\n",
    )
    registry_py = _write(src / "pkg" / "registry.py", "def register_all(): pass\n")
    _write(src / "pkg" / "orchestration" / "__init__.py", "")
    _write(src / "pkg" / "orchestration" / "engine.py", "class Engine: pass\n")

    test_engine = _write(
        tests / "orchestration" / "test_engine.py",
        "from pkg.orchestration.engine import Engine\n",
    )

    affected = find_affected_test_files(
        changed_files=frozenset({registry_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected == frozenset({test_engine})


def test_multi_hop_barrel_and_cycle_safety(tmp_path: Path) -> None:
    """AC 5 (graph): Multi-hop barrel resolves to concrete module; cyclic barrels terminate."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(
        src / "pkg" / "__init__.py",
        "from pkg.sub import Thing\nfrom pkg.other import Other\n",
    )
    _write(src / "pkg" / "sub" / "__init__.py", "from .impl import Thing\n")
    impl_py = _write(src / "pkg" / "sub" / "impl.py", "class Thing: pass\n")
    _write(src / "pkg" / "other.py", "class Other: pass\n")

    # Cyclic barrel re-exports must not infinite-loop
    _write(src / "cyc_a" / "__init__.py", "from cyc_b import Loop\n")
    _write(src / "cyc_b" / "__init__.py", "from cyc_a import Loop\n")

    test_thing = _write(tests / "test_thing.py", "from pkg import Thing\n")
    _write(tests / "test_other.py", "from pkg import Other\n")
    test_cyc = _write(tests / "test_cyc.py", "from cyc_a import Loop\n")

    affected = find_affected_test_files(
        changed_files=frozenset({impl_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected == frozenset({test_thing})

    # Direct edit to cyc_a/__init__.py still selects test_cyc cleanly
    affected_cyc = find_affected_test_files(
        changed_files=frozenset({(src / "cyc_a" / "__init__.py").resolve()}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected_cyc == frozenset({test_cyc})


def test_non_test_helper_filtered_from_selected_tests_while_propagating(tmp_path: Path) -> None:
    """AC 6: Helper modules under tests/ propagate BFS edges but are excluded from selection."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    auth_py = _write(src / "pkg" / "auth.py", "def login(): return True\n")
    fake_py = _write(tests / "fakes" / "auth_fake.py", "from pkg.auth import login\n")
    test_login = _write(
        tests / "web" / "test_login.py", "from tests.fakes.auth_fake import login\n"
    )
    custom_spec = _write(
        tests / "web" / "spec_login.py", "from tests.fakes.auth_fake import login\n"
    )

    # Editing src/pkg/auth.py selects ONLY test_login.py (excludes auth_fake.py and spec_login.py)
    affected_from_src = find_affected_test_files(
        changed_files=frozenset({auth_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected_from_src == frozenset({test_login})

    # Editing tests/fakes/auth_fake.py directly selects ONLY test_login.py
    affected_from_fake = find_affected_test_files(
        changed_files=frozenset({fake_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected_from_fake == frozenset({test_login})

    # Custom test_file_globs honors custom test filename patterns
    affected_custom = find_affected_test_files(
        changed_files=frozenset({auth_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        test_file_globs=("spec_*.py",),
    )
    assert affected_custom == frozenset({custom_spec})


def test_deleted_module_under_package_with_init_still_selects_test(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "core" / "__init__.py", "")
    deleted_a = (src / "pkg" / "core" / "a.py").resolve(strict=False)
    test_a = _write(tests / "core" / "test_a.py", "from pkg.core import a\n")

    affected = find_affected_test_files(
        changed_files=frozenset({deleted_a}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected == frozenset({test_a})


def test_direct_edit_to_test_package_init_selects_subpackage_consumers(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    fakes_init = _write(tests / "fakes" / "__init__.py", 'DEFAULT_TOKEN = "abc"\n')
    _write(tests / "fakes" / "auth_fake.py", "def fake_login(): return True\n")
    test_login = _write(
        tests / "web" / "test_login.py",
        "from tests.fakes.auth_fake import fake_login\n",
    )

    affected = find_affected_test_files(
        changed_files=frozenset({fakes_init}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert affected == frozenset({test_login})


def test_symbol_scoping_through_composition_root_and_top_level_failsafe(tmp_path: Path) -> None:
    """AC 3 & AC 4: Body-only edit narrows through container; top-level edit or flag falls back."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    _write(src / "pkg" / "dashboard" / "__init__.py", "")
    deps_py = _write(
        src / "pkg" / "dashboard" / "deps.py",
        (
            "DEFAULT_TITLE = 'home'\n"  # line 1
            "class DashboardDeps:\n"  # line 2
            "    def get_title(self) -> str:\n"  # line 3
            "        return DEFAULT_TITLE\n"  # line 4 (method body)
            "\n"  # line 5
            "def unrelated_helper() -> int:\n"  # line 6
            "    return 42\n"  # line 7
        ),
    )
    _write(src / "pkg" / "composition" / "__init__.py", "")
    _write(
        src / "pkg" / "composition" / "container.py",
        (
            "from pkg.dashboard.deps import DashboardDeps\n"
            "\n"
            "def build_fastapi_app():\n"
            "    return DashboardDeps().get_title()\n"
            "\n"
            "def build_config_source():\n"
            "    return {'env': 'prod'}\n"
        ),
    )

    test_app = _write(
        tests / "dashboard" / "test_app.py",
        "from pkg.composition.container import build_fastapi_app\n",
    )
    test_validate = _write(
        tests / "cli" / "test_validate.py",
        "from pkg.composition.container import build_config_source\n",
    )

    # AC 3: Body-only edit to DashboardDeps.get_title (line 4) taints build_fastapi_app only.
    scoped = analyze_impact_graph_detailed(
        changed_files=frozenset({deps_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        changed_lines={deps_py: frozenset({4})},
        symbol_level_diff=True,
    )
    assert scoped.affected_tests == frozenset({test_app})
    assert "tests/dashboard/test_app.py" in scoped.traces
    trace = scoped.traces["tests/dashboard/test_app.py"]
    assert trace == (
        TraceStep(
            source="pkg.dashboard.deps",
            target="pkg.composition.container",
            edge_kind="import",
            detail="DashboardDeps, build_fastapi_app",
        ),
        TraceStep(
            source="pkg.composition.container",
            target="tests/dashboard/test_app.py",
            edge_kind="import",
            detail="build_fastapi_app",
        ),
    )

    # AC 4a: Top-level edit (line 1) falls back to whole-module dirty -> selects both tests.
    top_level = analyze_impact_graph_detailed(
        changed_files=frozenset({deps_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        changed_lines={deps_py: frozenset({1})},
        symbol_level_diff=True,
    )
    assert top_level.affected_tests == frozenset({test_app, test_validate})

    # AC 4b: symbol_level_diff=False disables narrowing -> selects both tests.
    disabled = analyze_impact_graph_detailed(
        changed_files=frozenset({deps_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        changed_lines={deps_py: frozenset({4})},
        symbol_level_diff=False,
    )
    assert disabled.affected_tests == frozenset({test_app, test_validate})


def test_facade_reexport_preservation_under_symbol_scoping(tmp_path: Path) -> None:
    """Facade re-exporting an edited symbol preserves downstream recall while pruning others."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    deps_py = _write(
        src / "pkg" / "deps.py",
        (
            "class DashboardDeps:\n"  # line 1
            "    def title(self) -> str:\n"  # line 2
            "        return 'ok'\n"  # line 3
            "\n"  # line 4
            "def other() -> int:\n"  # line 5
            "    return 1\n"  # line 6
        ),
    )
    _write(
        src / "pkg" / "facade.py",
        ("from pkg.deps import DashboardDeps as Deps\n\ndef unrelated() -> int:\n    return 0\n"),
    )
    test_deps = _write(tests / "test_facade_deps.py", "from pkg.facade import Deps\n")
    _write(tests / "test_facade_unrelated.py", "from pkg.facade import unrelated\n")

    result = analyze_impact_graph_detailed(
        changed_files=frozenset({deps_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        changed_lines={deps_py: frozenset({3})},
        symbol_level_diff=True,
    )
    assert result.affected_tests == frozenset({test_deps})


def test_lazy_import_scoping_and_boundaries(tmp_path: Path) -> None:
    """AC 5 & AC 7: Lazy import scoping isolates unrelated funcs; boundaries isolate dispatchers."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    _write(src / "pkg" / "composition" / "__init__.py", "")
    container_py = _write(
        src / "pkg" / "composition" / "container.py",
        (
            "def build_fastapi_app() -> str:\n"  # line 1
            "    return 'app'\n"  # line 2
        ),
    )
    _write(src / "pkg" / "cli" / "__init__.py", "")
    serve_py = _write(
        src / "pkg" / "cli" / "serve.py",
        (
            "def run_serve() -> str:\n"
            "    import pkg.composition.container as container\n"
            "    return container.build_fastapi_app()\n"
            "\n"
            "def format_version() -> str:\n"
            "    return '1.0.0'\n"
        ),
    )
    _write(
        src / "pkg" / "cli" / "entrypoint.py",
        "from pkg.cli.serve import run_serve\ndef main(): return run_serve()\n",
    )

    test_serve = _write(tests / "cli" / "test_serve.py", "from pkg.cli.serve import run_serve\n")
    _write(tests / "cli" / "test_version.py", "from pkg.cli.serve import format_version\n")
    test_entry = _write(tests / "cli" / "test_entry.py", "from pkg.cli.entrypoint import main\n")

    # AC 5: Body-only edit to container.build_fastapi_app selects run_serve & entrypoint,
    # NOT test_version (`from pkg.cli.serve import format_version`).
    scoped = analyze_impact_graph_detailed(
        changed_files=frozenset({container_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        changed_lines={container_py: frozenset({2})},
        symbol_level_diff=True,
    )
    assert scoped.affected_tests == frozenset({test_serve, test_entry})
    serve_trace = scoped.traces["tests/cli/test_serve.py"]
    assert serve_trace[0].edge_kind == "lazy_import"
    assert serve_trace[0].target == "pkg.cli.serve"

    # AC 7a: ignore_lazy_imports_in skips function-local lazy imports inside cli/serve.py.
    ignored_lazy = analyze_impact_graph_detailed(
        changed_files=frozenset({container_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        boundaries=BoundariesConfig(ignore_lazy_imports_in=("src/pkg/cli/serve.py",)),
    )
    assert ignored_lazy.affected_tests == frozenset()

    # AC 7b: stop_traversal_globs stops outbound src->src from serve.py while keeping direct tests.
    stopped = analyze_impact_graph_detailed(
        changed_files=frozenset({container_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        changed_lines={container_py: frozenset({2})},
        boundaries=BoundariesConfig(stop_traversal_globs=("src/pkg/cli/serve.py",)),
    )
    assert stopped.affected_tests == frozenset({test_serve})

    # Directly editing serve.py itself still propagates through stop_traversal_globs.
    direct_serve = analyze_impact_graph_detailed(
        changed_files=frozenset({serve_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        boundaries=BoundariesConfig(stop_traversal_globs=("src/pkg/cli/serve.py",)),
    )
    assert test_serve in direct_serve.affected_tests
    assert test_entry in direct_serve.affected_tests


def test_provenance_traces_and_top_three_fanout_hubs(tmp_path: Path) -> None:
    """AC 6: Shortest-path traces and top 3 intermediate fan-out hubs sorted by (-count, node)."""
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    core_py = _write(src / "pkg" / "core.py", "VAL = 1\n")
    _write(src / "pkg" / "hub_a.py", "from pkg.core import VAL\n")
    _write(src / "pkg" / "hub_b.py", "from pkg.core import VAL\n")
    _write(src / "pkg" / "hub_c.py", "from pkg.core import VAL\n")
    _write(src / "pkg" / "hub_d.py", "from pkg.core import VAL\n")

    # hub_a -> 4 tests, hub_b -> 3 tests, hub_c -> 2 tests, hub_d -> 1 test
    for idx in range(4):
        _write(tests / f"test_a{idx}.py", "import pkg.hub_a\n")
    for idx in range(3):
        _write(tests / f"test_b{idx}.py", "import pkg.hub_b\n")
    for idx in range(2):
        _write(tests / f"test_c{idx}.py", "import pkg.hub_c\n")
    _write(tests / "test_d0.py", "import pkg.hub_d\n")
    direct_test = _write(tests / "test_direct.py", "def test_ok(): assert True\n")

    result = analyze_impact_graph_detailed(
        changed_files=frozenset({core_py, direct_test}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
    )
    assert len(result.affected_tests) == 11
    assert result.top_hubs == (
        HubStat(node="pkg.hub_a", count=4, edge_kind="import"),
        HubStat(node="pkg.hub_b", count=3, edge_kind="import"),
        HubStat(node="pkg.hub_c", count=2, edge_kind="import"),
    )
    assert result.traces["tests/test_direct.py"] == (
        TraceStep(
            source="tests/test_direct.py",
            target="tests/test_direct.py",
            edge_kind="direct_change",
            detail="",
        ),
    )
    assert result.traces["tests/test_a0.py"] == (
        TraceStep(source="pkg.core", target="pkg.hub_a", edge_kind="import", detail=""),
        TraceStep(source="pkg.hub_a", target="tests/test_a0.py", edge_kind="import", detail=""),
    )


def test_intra_module_helper_edit_expands_to_public_callers_and_top_level(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    src = root / "src"
    tests = root / "tests"

    _write(src / "pkg" / "__init__.py", "")
    service_py = _write(
        src / "pkg" / "service.py",
        "def _validate(x: int) -> bool:\n"
        "    return x >= 0\n"
        "\n"
        "def process(x: int) -> bool:\n"
        "    return _validate(x)\n"
        "\n"
        "def unrelated() -> int:\n"
        "    return 1\n",
    )
    test_process = _write(
        tests / "test_service.py",
        "from pkg.service import process\n\ndef test_p(): assert process(0)\n",
    )
    test_unrelated = _write(
        tests / "test_unrelated.py",
        "from pkg.service import unrelated\n\ndef test_u(): assert unrelated() == 1\n",
    )

    result = analyze_impact_graph_detailed(
        changed_files=frozenset({service_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        changed_lines={service_py: frozenset({2})},
        symbol_level_diff=True,
    )
    assert result.affected_tests == frozenset({test_process})
    assert test_unrelated not in result.affected_tests

    # When a top-level statement calls `_validate`, editing `_validate` taints module import
    # ("*") and must fall back to whole-module dirty so `test_unrelated` is also selected.
    _write(
        service_py,
        "def _validate(x: int) -> bool:\n"
        "    return x >= 0\n"
        "\n"
        "DEFAULT_OK = _validate(1)\n"
        "\n"
        "def process(x: int) -> bool:\n"
        "    return _validate(x)\n"
        "\n"
        "def unrelated() -> int:\n"
        "    return 1\n",
    )
    result_top = analyze_impact_graph_detailed(
        changed_files=frozenset({service_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
        changed_lines={service_py: frozenset({2})},
        symbol_level_diff=True,
    )
    assert result_top.affected_tests == frozenset({test_process, test_unrelated})


def test_pure_deletion_immediately_after_function_falls_back_to_whole_module(
    tmp_path: Path,
) -> None:
    import ast

    from pytest_ast_impact.git_diff import parse_unified_diff_hunks
    from pytest_ast_impact.symbols import map_changed_lines_to_symbols

    # After deleting `def bar(): return 2` (lines 3-5), git diff -U0 emits `@@ -3,3 +2,0 @@`
    diff_text = (
        "diff --git a/src/pkg/mod.py b/src/pkg/mod.py\n"
        "--- a/src/pkg/mod.py\n"
        "+++ b/src/pkg/mod.py\n"
        "@@ -3,3 +2,0 @@\n"
        "-\n"
        "-def bar():\n"
        "-    return 2\n"
    )
    hunks = parse_unified_diff_hunks(diff_text)
    changed_lines = hunks["src/pkg/mod.py"]
    new_tree = ast.parse("def foo():\n    return 1\n")
    # Must NOT narrow to {"foo"} — deleting a top-level def must return None (whole-module dirty)
    assert map_changed_lines_to_symbols(new_tree, changed_lines) is None
