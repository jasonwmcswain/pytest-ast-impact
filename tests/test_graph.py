from __future__ import annotations

import logging
from pathlib import Path

import pytest

from pytest_ast_impact.graph import (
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
