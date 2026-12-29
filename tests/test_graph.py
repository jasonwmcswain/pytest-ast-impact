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

    # Relative `from . import sibling` in pkg/core/__init__.py resolves to pkg.core.sibling
    assert find_affected_test_files(
        changed_files=frozenset({sibling_py}),
        worktree_root=root,
        src_roots=[src],
        test_roots=[tests],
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
