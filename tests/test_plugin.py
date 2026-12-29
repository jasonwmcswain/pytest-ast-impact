from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _create_monolith_repo(
    repo: Path,
    extra_pyproject: str = "",
    fail_on_import_cli: bool = False,
) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    pyproject_text = '[tool.pytest.ini_options]\npythonpath = ["src"]\n' + (
        "\n" + extra_pyproject.strip() + "\n" if extra_pyproject.strip() else ""
    )
    _write(repo / "pyproject.toml", pyproject_text)
    _write(repo / "README.md", "# Demo\n")

    _write(repo / "src" / "pkg" / "__init__.py", "")
    _write(repo / "src" / "pkg" / "core" / "__init__.py", "")
    _write(repo / "src" / "pkg" / "core" / "a.py", "def value() -> int:\n    return 1\n")
    _write(repo / "src" / "pkg" / "web" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "web" / "b.py",
        "from pkg.core.a import value\n\ndef render() -> int:\n    return value() + 1\n",
    )
    _write(repo / "src" / "pkg" / "cli" / "__init__.py", "")
    _write(repo / "src" / "pkg" / "cli" / "c.py", "def run() -> int:\n    return 42\n")

    _write(
        repo / "tests" / "core" / "test_a.py",
        "from pkg.core import a\n\ndef test_a():\n    assert a.value() == 1\n",
    )
    _write(
        repo / "tests" / "web" / "test_b.py",
        "from pkg.web import b\n\ndef test_b():\n    assert b.render() == 2\n",
    )
    cli_test_body = (
        'raise RuntimeError("must not be imported when filtered")\n'
        if fail_on_import_cli
        else "from pkg.cli import c\n\ndef test_c():\n    assert c.run() == 42\n"
    )
    _write(repo / "tests" / "cli" / "test_c.py", cli_test_body)

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo.resolve()


def test_disabled_by_default_runs_all_tests_outside_git(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_one="def test_ok(): assert True")
    result = pytester.runpytest("-p", "no:ast_impact", "-p", "pytest_ast_impact.plugin")
    result.assert_outcomes(passed=1)


def test_direct_transitive_selection_and_pre_import_ignore(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path, fail_on_import_cli=True)
    _write(repo / "src" / "pkg" / "core" / "a.py", "def value() -> int:\n    return 1\n# edit\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["*ast-impact: filtered (2 test files from 1 changed*"])


def test_relative_imports_selected_end_to_end(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(
        repo / "src" / "pkg" / "web" / "b.py",
        "from ..core import a\n\ndef render() -> int:\n    return a.value() + 1\n",
    )
    _git(repo, "commit", "-am", "use relative import in web.b")

    _write(repo / "src" / "pkg" / "core" / "a.py", "def value() -> int:\n    return 1\n# change\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)


def test_circular_imports_handled_end_to_end(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "src" / "pkg" / "core" / "a.py", "import pkg.web.b\ndef value(): return 1\n")
    _write(repo / "src" / "pkg" / "web" / "b.py", "import pkg.core.a\ndef render(): return 2\n")
    _git(repo, "commit", "-am", "add mutual import")

    _write(
        repo / "src" / "pkg" / "core" / "a.py",
        "import pkg.web.b\ndef value(): return 1\n# touch\n",
    )

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)


def test_git_worktree_isolation_end_to_end(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _create_monolith_repo(pytester.path)
    worktree = (tmp_path / "agent-wt").resolve()
    _git(repo, "worktree", "add", "-b", "agent-branch", str(worktree))

    # Upstream commit on main modifies core/a.py AFTER worktree branched
    _write(repo / "src" / "pkg" / "core" / "a.py", "def value() -> int:\n    return 1\n# main\n")
    _git(repo, "commit", "-am", "upstream main commit")

    # Worktree agent modifies only cli/c.py
    _write(worktree / "src" / "pkg" / "cli" / "c.py", "def run() -> int:\n    return 42\n# wt\n")
    _git(worktree, "commit", "-am", "agent cli commit")

    monkeypatch.chdir(worktree)
    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        str(worktree),
    )
    assert result.ret == pytest.ExitCode.OK
    # Only test_c should run (NOT test_a or test_b from upstream main commit)
    result.assert_outcomes(passed=1)


def test_uncommitted_and_untracked_files_selected(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "src" / "pkg" / "cli" / "c.py", "def run() -> int:\n    return 42\n# unstaged\n")
    _write(repo / "tests" / "test_brand_new.py", "def test_new():\n    assert True\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)


def test_global_invalidator_conftest_triggers_full_fallback(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "tests" / "conftest.py", "import pytest\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(["*ast-impact: full_fallback (*conftest.py*"])


def test_fallback_globs_trigger_full_fallback(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(
        pytester.path,
        extra_pyproject='[tool.pytest_ast_impact]\nfallback_globs = ["migrations/**"]',
    )
    _write(repo / "migrations" / "001_init.sql", "CREATE TABLE t (id INT);\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(["*ast-impact: full_fallback (*migrations/**"])


def test_zero_change_short_circuit_exit_zero_by_default(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "README.md", "# Updated docs only\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["*ast-impact: filtered (0 test files*"])


def test_zero_change_short_circuit_exit_five_when_disabled(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(
        pytester.path,
        extra_pyproject="[tool.pytest_ast_impact]\nempty_exit_zero = false",
    )
    _write(repo / "README.md", "# Updated docs only\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.NO_TESTS_COLLECTED


def test_directory_traversal_and_conftest_fixtures_preserved(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(
        repo / "tests" / "web" / "conftest.py",
        "import pytest\n\n@pytest.fixture\ndef magic():\n    return 99\n",
    )
    _write(
        repo / "tests" / "web" / "nested" / "test_deep.py",
        "from pkg.web import b\n\n"
        "def test_deep(magic):\n"
        "    assert b.render() == 2 and magic == 99\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add nested test and fixture")

    _write(
        repo / "src" / "pkg" / "web" / "b.py",
        "from pkg.core.a import value\n\ndef render() -> int:\n    return value() + 1\n# tweak\n",
    )

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)


def test_extra_deps_selects_mapped_tests_for_non_python_asset(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(
        pytester.path,
        extra_pyproject=(
            '[tool.pytest_ast_impact.extra_deps]\n"src/pkg/web/templates/**" = ["tests/web/**"]'
        ),
    )
    _write(repo / "src" / "pkg" / "web" / "templates" / "home.html", "<h1>Hi</h1>\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


def test_deleted_source_module_still_selects_dependent_test(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    (repo / "src" / "pkg" / "cli" / "c.py").unlink()

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    # test_c.py is selected and fails to import deleted c.py (not silently skipped!)
    assert result.ret != pytest.ExitCode.OK
    result.assert_outcomes(errors=1)


def test_missing_base_ref_falls_back_safely_with_warning(pytester: pytest.Pytester) -> None:
    _create_monolith_repo(pytester.path)
    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=does-not-exist",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(["*ast-impact: full_fallback (*does-not-exist*"])


def test_invalid_plugin_config_falls_back_safely_with_warning(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_monolith_repo(
        pytester.path,
        extra_pyproject='[tool.pytest_ast_impact]\nsrc_roots = "not-a-list"',
    )
    report_path = repo / "fallback.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(
        [
            "*ast-impact: full_fallback (*src_roots*",
            "*pytest-ast-impact falling back to full suite*src_roots*",
        ]
    )

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "full_fallback"
    assert payload["selected_test_files"] is None
    assert payload["stats"]["selected_file_count"] is None
    assert "src_roots" in payload["fallback_reason"]


def test_malformed_pyproject_toml_falls_back_safely(tmp_path: Path) -> None:
    from pytest_ast_impact.plugin import build_impact_plan

    repo = _create_monolith_repo(tmp_path / "broken-toml")
    _write(repo / "pyproject.toml", "[tool.pytest_ast_impact\nbroken = true\n")

    plan, _, is_error = build_impact_plan(repo, base_ref_override="main")
    assert is_error is True
    assert plan.mode == "full_fallback"
    assert plan.fallback_reason is not None
    assert "pyproject.toml" in plan.fallback_reason


def test_impact_report_json_and_explain_output(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "src" / "pkg" / "core" / "a.py", "def value() -> int:\n    return 1\n# edit\n")
    report_path = repo / "artifacts" / "impact.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-explain",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(
        [
            "*ast-impact explanation*",
            "*src/pkg/core/a.py*",
            "*tests/core/test_a.py*",
            "*tests/web/test_b.py*",
        ]
    )

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "filtered"
    assert payload["base_ref"] == "main"
    assert payload["worktree_root"] == str(repo)
    assert payload["fallback_reason"] is None
    assert payload["changed_files"] == ["src/pkg/core/a.py"]
    assert payload["selected_test_files"] == [
        "tests/core/test_a.py",
        "tests/web/test_b.py",
    ]
    assert payload["stats"]["changed_count"] == 1
    assert payload["stats"]["selected_file_count"] == 2
    assert isinstance(payload["stats"]["analysis_ms"], int)
    assert payload["stats"]["analysis_ms"] >= 0


def test_pytest_ignore_collect_respects_user_ignore_flags(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)

    # Disabled mode: --ignore must still work
    res_disabled = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--ignore=tests/cli/test_c.py",
    )
    assert res_disabled.ret == pytest.ExitCode.OK
    res_disabled.assert_outcomes(passed=2)

    # Filtered mode: --ignore must still exclude an otherwise-selected test
    _write(repo / "src" / "pkg" / "core" / "a.py", "def value() -> int:\n    return 1\n# edit\n")
    res_filtered = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--ignore=tests/web/test_b.py",
    )
    assert res_filtered.ret == pytest.ExitCode.OK
    res_filtered.assert_outcomes(passed=1)


def test_pytest_ignore_collect_returns_none_for_dirs_conftest_init_and_selected(
    tmp_path: Path,
) -> None:
    from pytest_ast_impact.config import ImpactPlan
    from pytest_ast_impact.plugin import PLAN_KEY, pytest_ignore_collect

    selected_file = (tmp_path / "tests" / "test_a.py").resolve()
    unselected_file = (tmp_path / "tests" / "test_b.py").resolve()
    conftest_file = (tmp_path / "tests" / "conftest.py").resolve()
    init_file = (tmp_path / "tests" / "__init__.py").resolve()
    tests_dir = (tmp_path / "tests").resolve()
    tests_dir.mkdir(parents=True)

    class _FakeConfig:
        def __init__(self, plan: ImpactPlan) -> None:
            self.stash = {PLAN_KEY: plan}

    filtered_cfg = _FakeConfig(
        ImpactPlan(
            mode="filtered",
            base_ref="main",
            selected_test_files=frozenset({selected_file}),
        )
    )
    assert pytest_ignore_collect(tests_dir, filtered_cfg) is None  # type: ignore[arg-type]
    assert pytest_ignore_collect(conftest_file, filtered_cfg) is None  # type: ignore[arg-type]
    assert pytest_ignore_collect(init_file, filtered_cfg) is None  # type: ignore[arg-type]
    assert pytest_ignore_collect(selected_file, filtered_cfg) is None  # type: ignore[arg-type]
    assert pytest_ignore_collect(unselected_file, filtered_cfg) is True  # type: ignore[arg-type]

    disabled_cfg = _FakeConfig(ImpactPlan(mode="disabled", base_ref="main"))
    assert pytest_ignore_collect(unselected_file, disabled_cfg) is None  # type: ignore[arg-type]


def test_conftest_fixture_dependency_runs_tests_without_direct_import(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(
        repo / "tests" / "web" / "conftest.py",
        "import pytest\nfrom pkg.web.b import render\n\n"
        "@pytest.fixture\ndef rendered():\n    return render()\n",
    )
    _write(
        repo / "tests" / "web" / "test_fixture_only.py",
        "def test_uses_fixture(rendered):\n    assert rendered == 2\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add fixture-only web test")

    _write(
        repo / "src" / "pkg" / "web" / "b.py",
        "from pkg.core.a import value\n\ndef render() -> int:\n    return value() + 1\n# edit\n",
    )

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)


def test_relative_impact_report_uses_invocation_dir_even_after_chdir(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_monolith_repo(pytester.path)
    subdir = repo / "other_cwd"
    subdir.mkdir()
    _write(
        repo / "tests" / "cli" / "test_c.py",
        f"import os\nfrom pkg.cli import c\n\ndef test_c():\n    os.chdir({str(subdir)!r})\n"
        "    assert c.run() == 42\n",
    )

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-report=reports/out.json",
    )
    assert result.ret == pytest.ExitCode.OK
    assert (repo / "reports" / "out.json").is_file()
    assert not (subdir / "reports" / "out.json").exists()


def test_unused_test_helper_and_test_init_edit_exit_zero(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "tests" / "__init__.py", "# marker\n")
    _write(repo / "tests" / "unused_helper.py", "HELPER = 1\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK


def test_di_subtype_selection_explain_and_report_schema(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "src" / "pkg" / "users" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "users" / "interfaces.py",
        "class UserRepo:\n    def get(self) -> str:\n        return 'base'\n",
    )
    _write(
        repo / "src" / "pkg" / "users" / "postgres.py",
        "from pkg.users.interfaces import UserRepo\n\n"
        "class PostgresRepo(UserRepo):\n    def get(self) -> str:\n        return 'pg'\n",
    )
    _write(
        repo / "tests" / "users" / "test_users.py",
        "from pkg.users.interfaces import UserRepo\n\n"
        "def test_user_repo_interface():\n    assert UserRepo().get() == 'base'\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add UserRepo interface and PostgresRepo impl")

    # Modify only the implementation module (not imported directly by test_users.py)
    _write(
        repo / "src" / "pkg" / "users" / "postgres.py",
        "from pkg.users.interfaces import UserRepo\n\n"
        "class PostgresRepo(UserRepo):\n    def get(self) -> str:\n        return 'pg-v2'\n",
    )
    report_path = repo / "artifacts" / "di_report.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-explain",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(
        [
            "*ast-impact explanation*",
            "*di_enabled: True*",
            "*di_adapters:*subtype*",
            "*di_bindings_file_loaded: False*",
            "*di_edges_used (1):*",
            "*subtype: pkg.users.postgres -> pkg.users.interfaces*",
            "*tests/users/test_users.py*",
        ]
    )

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "filtered"
    assert payload["changed_files"] == ["src/pkg/users/postgres.py"]
    assert payload["selected_test_files"] == ["tests/users/test_users.py"]
    assert "di" in payload
    assert payload["di"]["enabled"] is True
    assert "subtype" in payload["di"]["adapters"]
    assert payload["di"]["bindings_file_loaded"] is False
    assert payload["di"]["edges_indexed"] >= 1
    assert payload["di"]["edges_traversed"] >= 1


def test_di_fastapi_dependency_overrides_and_depends_end_to_end(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "src" / "pkg" / "web" / "deps.py", "def get_db() -> str:\n    return 'prod'\n")
    _write(
        repo / "src" / "pkg" / "web" / "fake_deps.py",
        "def get_fake_db() -> str:\n    return 'fake'\n",
    )
    _write(
        repo / "src" / "pkg" / "web" / "overrides.py",
        "from pkg.web.deps import get_db\n"
        "from pkg.web.fake_deps import get_fake_db\n\n"
        "class App:\n    dependency_overrides: dict[object, object] = {}\n\n"
        "app = App()\n"
        "app.dependency_overrides[get_db] = get_fake_db\n",
    )
    _write(
        repo / "src" / "pkg" / "web" / "routes.py",
        "from pkg.web.deps import get_db\n\n"
        "def Depends(dep):\n    return dep\n\n"
        "def endpoint(db=Depends(get_db)) -> str:\n    return db()\n",
    )
    _write(
        repo / "tests" / "web" / "test_routes.py",
        "from pkg.web.routes import endpoint\n\n"
        "def test_endpoint():\n    assert endpoint() == 'prod'\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add fastapi-style Depends and dependency_overrides")

    # Modify only the override provider module; test_routes.py does not import fake_deps.py
    _write(
        repo / "src" / "pkg" / "web" / "fake_deps.py",
        "def get_fake_db() -> str:\n    return 'fake-v2'\n",
    )

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


def test_di_pytest_plugins_in_subdir_conftest_selects_subdir_tests(
    pytester: pytest.Pytester,
) -> None:
    from pytest_ast_impact.plugin import build_impact_plan

    repo = _create_monolith_repo(pytester.path)
    _write(
        repo / "src" / "pkg" / "web" / "plugin_fixtures.py",
        "import pytest\n\n@pytest.fixture\ndef custom_token() -> str:\n    return 'tok'\n",
    )
    _write(
        repo / "tests" / "web" / "conftest.py",
        'pytest_plugins = ["pkg.web.plugin_fixtures"]\n',
    )
    _write(
        repo / "tests" / "web" / "test_via_plugin.py",
        "def test_uses_plugin_fixture(custom_token: str) -> None:\n"
        "    assert custom_token == 'tok'\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "register pytest_plugins in tests/web/conftest.py")

    # Modify only the fixture plugin module (conftest.py itself is unchanged)
    _write(
        repo / "src" / "pkg" / "web" / "plugin_fixtures.py",
        "import pytest\n\n@pytest.fixture\ndef custom_token() -> str:\n    return 'tok'\n# edit\n",
    )

    # Verify subdir conftest scoping in ImpactPlan (pytest 9 forbids non-top-level
    # pytest_plugins at collection time, so we verify scoping via build_impact_plan)
    plan, _, is_error = build_impact_plan(repo, base_ref_override="main")
    assert is_error is False
    assert plan.mode == "filtered"
    assert plan.selected_test_files == frozenset(
        {
            (repo / "tests" / "web" / "test_b.py").resolve(),
            (repo / "tests" / "web" / "test_via_plugin.py").resolve(),
        }
    )
    assert plan.di is not None
    assert any("pytest_plugins:" in edge for edge in plan.di.traversed_edges)

    # Now move pytest_plugins to top-level conftest.py and verify full pytester execution
    (repo / "tests" / "web" / "conftest.py").unlink()
    _write(repo / "conftest.py", 'pytest_plugins = ["pkg.web.plugin_fixtures"]\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "move pytest_plugins to top-level conftest.py")
    _write(
        repo / "src" / "pkg" / "web" / "plugin_fixtures.py",
        "import pytest\n\n@pytest.fixture\ndef custom_token() -> str:\n    return 'tok'\n# v2\n",
    )

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=4)


def test_di_sync_bindings_file_selects_config_impacted_test(pytester: pytest.Pytester) -> None:
    from pytest_ast_impact.di.sync import sync_bindings

    repo = _create_monolith_repo(pytester.path)
    _write(repo / "config" / "services.yaml", "cli_runner: pkg.cli.c\n")

    code, _ = sync_bindings(repo)
    assert code == 0
    assert (repo / ".ast-impact-bindings.toml").is_file()

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add config/services.yaml and synced bindings")

    # Modify non-Python config file mapped via Layer 2 .ast-impact-bindings.toml
    _write(repo / "config" / "services.yaml", "cli_runner: pkg.cli.c\n# updated\n")
    report_path = repo / "sync_report.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "filtered"
    assert payload["selected_test_files"] == ["tests/cli/test_c.py"]
    assert payload["di"]["enabled"] is True
    assert payload["di"]["bindings_file_loaded"] is True


def test_malformed_bindings_file_triggers_full_fallback_with_warning(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / ".ast-impact-bindings.toml", "schema_version = 99\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "commit malformed bindings file")

    _write(repo / "src" / "pkg" / "cli" / "c.py", "def run() -> int:\n    return 42\n# edit\n")
    report_path = repo / "bad_bindings.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(
        [
            "*ast-impact: full_fallback (*schema_version*",
            "*pytest-ast-impact falling back to full suite*schema_version*",
        ]
    )

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "full_fallback"
    assert payload["selected_test_files"] is None
    assert "schema_version" in payload["fallback_reason"]


def test_unknown_di_adapter_triggers_full_fallback_with_warning(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_monolith_repo(
        pytester.path,
        extra_pyproject='[tool.pytest_ast_impact.di]\nadapters = ["does_not_exist"]',
    )
    _write(repo / "src" / "pkg" / "cli" / "c.py", "def run() -> int:\n    return 42\n# edit\n")

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(
        [
            "*ast-impact: full_fallback (*does_not_exist*",
            "*pytest-ast-impact falling back to full suite*does_not_exist*",
        ]
    )


def test_failing_di_adapter_error_triggers_full_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pytest_ast_impact.di import DIAdapterError
    from pytest_ast_impact.plugin import build_impact_plan

    repo = _create_monolith_repo(tmp_path / "failing-adapter")
    _write(repo / "src" / "pkg" / "cli" / "c.py", "def run() -> int:\n    return 42\n# edit\n")

    def _boom() -> dict[str, object]:
        raise DIAdapterError("synthetic adapter crash")

    monkeypatch.setattr("pytest_ast_impact.di.discover_adapters", _boom)

    plan, _, is_error = build_impact_plan(repo, base_ref_override="main")
    assert is_error is True
    assert plan.mode == "full_fallback"
    assert plan.fallback_reason is not None
    assert "synthetic adapter crash" in plan.fallback_reason


def test_di_enabled_false_disables_layer1_and_layer2(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(
        pytester.path,
        extra_pyproject="[tool.pytest_ast_impact.di]\nenabled = false",
    )
    _write(repo / "src" / "pkg" / "users" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "users" / "interfaces.py",
        "class UserRepo:\n    def get(self) -> str:\n        return 'base'\n",
    )
    _write(
        repo / "src" / "pkg" / "users" / "postgres.py",
        "from pkg.users.interfaces import UserRepo\n\n"
        "class PostgresRepo(UserRepo):\n    def get(self) -> str:\n        return 'pg'\n",
    )
    _write(
        repo / "tests" / "users" / "test_users.py",
        "from pkg.users.interfaces import UserRepo\n\n"
        "def test_user_repo_interface():\n    assert UserRepo().get() == 'base'\n",
    )
    _write(
        repo / ".ast-impact-bindings.toml",
        "schema_version = 1\n\n[module_bindings]\n\n[file_deps]\n"
        '"config/services.yaml" = ["pkg.cli.c"]\n',
    )
    _write(repo / "config" / "services.yaml", "cli_runner: pkg.cli.c\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add subtype impl and bindings with di.enabled=false")

    # Modify both the subtype impl and the config file; neither should select tests when disabled
    _write(
        repo / "src" / "pkg" / "users" / "postgres.py",
        "from pkg.users.interfaces import UserRepo\n\n"
        "class PostgresRepo(UserRepo):\n    def get(self) -> str:\n        return 'pg-v2'\n",
    )
    _write(repo / "config" / "services.yaml", "cli_runner: pkg.cli.c\n# updated\n")
    report_path = repo / "di_disabled.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-explain",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "*ast-impact: filtered (0 test files*",
            "*di_enabled: False*",
        ]
    )

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "filtered"
    assert payload["selected_test_files"] == []
    assert payload["unmatched_sync_configs"] == []
    assert payload["di"] == {
        "enabled": False,
        "adapters": [],
        "bindings_file_loaded": False,
        "edges_indexed": 0,
        "edges_traversed": 0,
    }


def _create_barrel_monolith_repo(
    repo: Path,
    *,
    init_body: str | None = None,
    extra_pyproject: str = "",
) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    pyproject_text = '[tool.pytest.ini_options]\npythonpath = ["src"]\n' + (
        "\n" + extra_pyproject.strip() + "\n" if extra_pyproject.strip() else ""
    )
    _write(repo / "pyproject.toml", pyproject_text)

    default_init = (
        "from pkg.cli.main import main\n"
        "from pkg.composition.container import build_container\n\n"
        '__all__ = ["build_container", "main"]\n'
    )
    _write(repo / "src" / "pkg" / "__init__.py", default_init if init_body is None else init_body)
    _write(repo / "src" / "pkg" / "cli" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "cli" / "validate.py",
        "def is_valid(val: str) -> bool:\n    return bool(val)\n",
    )
    _write(
        repo / "src" / "pkg" / "cli" / "main.py",
        "from pkg.cli.validate import is_valid\n\n"
        "def main(arg: str = 'ok') -> bool:\n    return is_valid(arg)\n",
    )
    _write(repo / "src" / "pkg" / "composition" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "composition" / "container.py",
        "def build_container() -> dict[str, str]:\n    return {'env': 'test'}\n",
    )
    _write(repo / "src" / "pkg" / "orchestration" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "orchestration" / "engine.py",
        "class Engine:\n    def run(self) -> str:\n        return 'done'\n",
    )

    _write(
        repo / "tests" / "cli" / "test_cli.py",
        "from pkg.cli.main import main\n\ndef test_cli():\n    assert main('hi') is True\n",
    )
    _write(
        repo / "tests" / "test_barrel_main.py",
        "from pkg import main\n\ndef test_barrel_main():\n    assert main('hi') is True\n",
    )
    _write(
        repo / "tests" / "core" / "test_container.py",
        "from pkg import build_container\n\n"
        "def test_container():\n    assert build_container()['env'] == 'test'\n",
    )
    _write(
        repo / "tests" / "orchestration" / "test_engine.py",
        "from pkg.orchestration.engine import Engine\n\n"
        "def test_engine():\n    assert Engine().run() == 'done'\n",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial barrel monolith")
    return repo.resolve()


def test_barrel_and_ancestor_pruning_monolith_end_to_end(pytester: pytest.Pytester) -> None:
    repo = _create_barrel_monolith_repo(pytester.path)
    _write(
        repo / "src" / "pkg" / "cli" / "validate.py",
        "def is_valid(val: str) -> bool:\n    return bool(val)\n# edit\n",
    )
    report_path = repo / "barrel_report.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "filtered"
    assert payload["selected_test_files"] == [
        "tests/cli/test_cli.py",
        "tests/test_barrel_main.py",
    ]
    assert payload["unmatched_sync_configs"] == []


def test_non_test_helper_filtered_from_selected_test_files_and_propagates(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(
        repo / "src" / "pkg" / "auth.py",
        "def authenticate(user: str) -> bool:\n    return user == 'alice'\n",
    )
    _write(repo / "tests" / "fakes" / "__init__.py", "")
    _write(
        repo / "tests" / "fakes" / "auth_fake.py",
        "from pkg.auth import authenticate\n\n"
        "def fake_login(user: str) -> bool:\n    return authenticate(user)\n",
    )
    _write(
        repo / "tests" / "web" / "test_login.py",
        "from fakes.auth_fake import fake_login\n\n"
        "def test_login():\n    assert fake_login('alice') is True\n",
    )
    _write(
        repo / "pyproject.toml",
        '[tool.pytest.ini_options]\npythonpath = ["src", "tests"]\n',
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add auth module, fake helper, and login test")

    # 1. Editing src/pkg/auth.py propagates through tests/fakes/auth_fake.py to test_login.py,
    #    while excluding tests/fakes/auth_fake.py from selected_test_files.
    _write(
        repo / "src" / "pkg" / "auth.py",
        "def authenticate(user: str) -> bool:\n    return user == 'alice'\n# edit\n",
    )
    report_src = repo / "helper_src_report.json"
    result_src = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_src}",
    )
    assert result_src.ret == pytest.ExitCode.OK
    result_src.assert_outcomes(passed=1)
    payload_src = json.loads(report_src.read_text(encoding="utf-8"))
    assert payload_src["selected_test_files"] == ["tests/web/test_login.py"]
    assert "tests/fakes/auth_fake.py" not in payload_src["selected_test_files"]

    # Commit the auth edit, then edit tests/fakes/auth_fake.py directly
    _git(repo, "commit", "-am", "commit auth edit")
    _write(
        repo / "tests" / "fakes" / "auth_fake.py",
        "from pkg.auth import authenticate\n\n"
        "def fake_login(user: str) -> bool:\n    return authenticate(user)\n# helper edit\n",
    )
    report_helper = repo / "helper_direct_report.json"
    result_helper = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_helper}",
    )
    assert result_helper.ret == pytest.ExitCode.OK
    result_helper.assert_outcomes(passed=1)
    payload_helper = json.loads(report_helper.read_text(encoding="utf-8"))
    assert payload_helper["selected_test_files"] == ["tests/web/test_login.py"]


def test_side_effect_init_propagates_to_all_package_consumers(pytester: pytest.Pytester) -> None:
    side_effect_init = (
        "from pkg.cli.main import main\n"
        "from pkg.composition.container import build_container\n\n"
        "def _register_all() -> None:\n"
        "    return None\n\n"
        "_register_all()\n"
    )
    repo = _create_barrel_monolith_repo(pytester.path, init_body=side_effect_init)
    _write(
        repo / "src" / "pkg" / "cli" / "validate.py",
        "def is_valid(val: str) -> bool:\n    return bool(val)\n# edit\n",
    )
    report_path = repo / "side_effect_report.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=4)

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["selected_test_files"] == [
        "tests/cli/test_cli.py",
        "tests/core/test_container.py",
        "tests/orchestration/test_engine.py",
        "tests/test_barrel_main.py",
    ]


def test_strict_init_ancestors_opt_in_restores_parent_package_propagation(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_barrel_monolith_repo(
        pytester.path,
        extra_pyproject="[tool.pytest_ast_impact]\nstrict_init_ancestors = true",
    )
    _write(
        repo / "src" / "pkg" / "cli" / "validate.py",
        "def is_valid(val: str) -> bool:\n    return bool(val)\n# edit\n",
    )
    report_path = repo / "strict_init_report.json"

    result = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_path}",
    )
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=4)

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["selected_test_files"] == [
        "tests/cli/test_cli.py",
        "tests/core/test_container.py",
        "tests/orchestration/test_engine.py",
        "tests/test_barrel_main.py",
    ]


def test_unmatched_sync_config_diagnostic_and_extra_deps_suppression(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_monolith_repo(pytester.path)
    _write(repo / "config" / "app.yaml", "feature_flag: true\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add config/app.yaml")

    # 1. Unmatched config edit emits diagnostic note in --impact-explain and JSON report
    _write(repo / "config" / "app.yaml", "feature_flag: false\n")
    report_unmatched = repo / "unmatched_sync.json"
    result_unmatched = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-explain",
        f"--impact-report={report_unmatched}",
    )
    assert result_unmatched.ret == pytest.ExitCode.OK
    result_unmatched.stdout.fnmatch_lines(
        [
            "*diagnostics:*",
            "*sync_config_globs matched config/app.yaml but 0 DI bindings referenced it*",
        ]
    )
    payload_unmatched = json.loads(report_unmatched.read_text(encoding="utf-8"))
    assert payload_unmatched["selected_test_files"] == []
    assert payload_unmatched["unmatched_sync_configs"] == ["config/app.yaml"]

    # 2. Covering config/app.yaml via extra_deps clears unmatched_sync_configs and selects tests
    _write(
        repo / "pyproject.toml",
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n\n'
        '[tool.pytest_ast_impact.extra_deps]\n"config/app.yaml" = ["tests/cli/test_c.py"]\n',
    )
    _git(repo, "commit", "-am", "cover config/app.yaml with extra_deps")

    _write(repo / "config" / "app.yaml", "feature_flag: true\n")
    report_covered = repo / "covered_sync.json"
    result_covered = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-explain",
        f"--impact-report={report_covered}",
    )
    assert result_covered.ret == pytest.ExitCode.OK
    result_covered.assert_outcomes(passed=1)
    assert "diagnostics:" not in result_covered.stdout.str()

    payload_covered = json.loads(report_covered.read_text(encoding="utf-8"))
    assert payload_covered["selected_test_files"] == ["tests/cli/test_c.py"]
    assert payload_covered["unmatched_sync_configs"] == []


def _create_stagerail_style_repo(
    repo: Path,
    *,
    extra_pyproject: str = "",
) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    pyproject_text = '[tool.pytest.ini_options]\npythonpath = ["src"]\n' + (
        "\n" + extra_pyproject.strip() + "\n" if extra_pyproject.strip() else ""
    )
    _write(repo / "pyproject.toml", pyproject_text)

    _write(repo / "src" / "pkg" / "__init__.py", "")
    _write(repo / "src" / "pkg" / "contracts" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "contracts" / "tickets.py",
        "class TicketPort:\n    def list_open(self) -> list[str]:\n        return []\n",
    )
    _write(repo / "src" / "pkg" / "tickets" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "tickets" / "jira.py",
        "from pkg.contracts.tickets import TicketPort\n\n"
        "class JiraClient(TicketPort):\n"
        "    def list_open(self) -> list[str]:\n"
        "        return ['JIRA-1']\n",
    )
    _write(
        repo / "src" / "pkg" / "tickets" / "linear.py",
        "from pkg.contracts.tickets import TicketPort\n\n"
        "class LinearClient(TicketPort):\n"
        "    def list_open(self) -> list[str]:\n"
        "        return ['LIN-1']\n",
    )
    _write(repo / "src" / "pkg" / "dashboard" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "dashboard" / "deps.py",
        "class DashboardDeps:\n"
        "    def title(self) -> str:\n"
        "        return 'v1'\n\n"
        "def unused_helper() -> int:\n"
        "    return 1\n",
    )
    _write(repo / "src" / "pkg" / "composition" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "composition" / "container.py",
        "from pkg.contracts.tickets import TicketPort\n"
        "from pkg.dashboard.deps import DashboardDeps\n\n"
        "class UnconfiguredTicket(TicketPort):\n"
        "    def list_open(self) -> list[str]:\n"
        "        return []\n\n"
        "def build_fastapi_app() -> str:\n"
        "    return DashboardDeps().title()\n\n"
        "def build_config_source() -> str:\n"
        "    return 'env'\n",
    )

    _write(
        repo / "tests" / "dashboard" / "test_dashboard.py",
        "from pkg.composition.container import build_fastapi_app\n\n"
        "def test_dashboard():\n    assert build_fastapi_app().startswith('v')\n",
    )
    _write(
        repo / "tests" / "cli" / "test_validate.py",
        "from pkg.composition.container import build_config_source\n\n"
        "def test_validate():\n    assert build_config_source() == 'env'\n",
    )
    _write(
        repo / "tests" / "tickets" / "test_jira.py",
        "from pkg.tickets.jira import JiraClient\n\n"
        "def test_jira():\n    assert JiraClient().list_open() == ['JIRA-1']\n",
    )
    _write(
        repo / "tests" / "tickets" / "test_linear.py",
        "from pkg.tickets.linear import LinearClient\n\n"
        "def test_linear():\n    assert LinearClient().list_open() == ['LIN-1']\n",
    )
    _write(
        repo / "tests" / "tickets" / "test_ticket_consumer.py",
        "from pkg.contracts.tickets import TicketPort\n\n"
        "def test_ticket_consumer():\n    assert TicketPort().list_open() == []\n",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial stagerail-style repo")
    return repo.resolve()


def test_v04_composition_root_subtype_and_symbol_scoping_end_to_end(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_stagerail_style_repo(pytester.path)

    # 1. Body-only edit to DashboardDeps selects ONLY dashboard test:
    #    - No transitive SubtypeAdapter collapse via UnconfiguredTicket(TicketPort)
    #    - No taint of unrelated build_config_source -> test_validate.py
    _write(
        repo / "src" / "pkg" / "dashboard" / "deps.py",
        "class DashboardDeps:\n"
        "    def title(self) -> str:\n"
        "        return 'v2'\n\n"
        "def unused_helper() -> int:\n"
        "    return 1\n",
    )
    report_body = repo / "body_edit.json"
    res_body = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_body}",
    )
    assert res_body.ret == pytest.ExitCode.OK
    res_body.assert_outcomes(passed=1)
    payload_body = json.loads(report_body.read_text(encoding="utf-8"))
    assert payload_body["selected_test_files"] == ["tests/dashboard/test_dashboard.py"]

    # 2. Directly editing JiraClient(TicketPort) selects jira + TicketPort consumer tests,
    #    while pruning boomerang into sibling LinearClient(TicketPort).
    _git(repo, "checkout", "--", "src/pkg/dashboard/deps.py")
    _write(
        repo / "src" / "pkg" / "tickets" / "jira.py",
        "from pkg.contracts.tickets import TicketPort\n\n"
        "class JiraClient(TicketPort):\n"
        "    def list_open(self) -> list[str]:\n"
        "        return ['JIRA-1']  # body edit\n",
    )
    report_jira = repo / "jira_edit.json"
    res_jira = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_jira}",
    )
    assert res_jira.ret == pytest.ExitCode.OK
    res_jira.assert_outcomes(passed=2)
    payload_jira = json.loads(report_jira.read_text(encoding="utf-8"))
    assert payload_jira["selected_test_files"] == [
        "tests/tickets/test_jira.py",
        "tests/tickets/test_ticket_consumer.py",
    ]


def test_v04_top_level_edit_and_symbol_level_diff_false_failsafe(
    pytester: pytest.Pytester,
) -> None:
    repo = _create_stagerail_style_repo(pytester.path)

    # 1. Top-level edit to dashboard/deps.py falls back to whole-module "*" dirty,
    #    tainting container.py as whole-module and selecting both dashboard and validate tests.
    _write(
        repo / "src" / "pkg" / "dashboard" / "deps.py",
        "MODULE_FLAG = True\n\n"
        "class DashboardDeps:\n"
        "    def title(self) -> str:\n"
        "        return 'v1'\n\n"
        "def unused_helper() -> int:\n"
        "    return 1\n",
    )
    report_top = repo / "top_level.json"
    res_top = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_top}",
    )
    assert res_top.ret == pytest.ExitCode.OK
    res_top.assert_outcomes(passed=2)
    payload_top = json.loads(report_top.read_text(encoding="utf-8"))
    assert payload_top["selected_test_files"] == [
        "tests/cli/test_validate.py",
        "tests/dashboard/test_dashboard.py",
    ]

    # 2. Setting symbol_level_diff = false also treats a body-only edit as whole-module dirty.
    _git(repo, "checkout", "--", "src/pkg/dashboard/deps.py")
    _write(
        repo / "pyproject.toml",
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n\n'
        "[tool.pytest_ast_impact]\nsymbol_level_diff = false\n",
    )
    _git(repo, "commit", "-am", "disable symbol_level_diff")

    _write(
        repo / "src" / "pkg" / "dashboard" / "deps.py",
        "class DashboardDeps:\n"
        "    def title(self) -> str:\n"
        "        return 'v3'\n\n"
        "def unused_helper() -> int:\n"
        "    return 1\n",
    )
    report_disabled = repo / "symbol_disabled.json"
    res_disabled = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_disabled}",
    )
    assert res_disabled.ret == pytest.ExitCode.OK
    res_disabled.assert_outcomes(passed=2)
    payload_disabled = json.loads(report_disabled.read_text(encoding="utf-8"))
    assert payload_disabled["selected_test_files"] == [
        "tests/cli/test_validate.py",
        "tests/dashboard/test_dashboard.py",
    ]


def test_v04_impact_trace_top_hubs_and_report_schema(pytester: pytest.Pytester) -> None:
    repo = _create_monolith_repo(
        pytester.path,
        extra_pyproject=(
            '[tool.pytest_ast_impact.extra_deps]\n"src/pkg/core/a.py" = ["tests/cli/test_c.py"]'
        ),
    )
    _write(
        repo / "src" / "pkg" / "core" / "a.py",
        "def value() -> int:\n    return 1  # edited\n",
    )
    report_path = repo / "trace_report.json"

    # 1. Exact path trace + --impact-explain + --impact-report
    res = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-explain",
        "--impact-trace=tests/web/test_b.py",
        f"--impact-report={report_path}",
    )
    assert res.ret == pytest.ExitCode.OK
    res.assert_outcomes(passed=3)
    res.stdout.fnmatch_lines(
        [
            "*ast-impact explanation*",
            "*top_fanout_hubs:*",
            "*pkg.web.b (+* tests)*",
            "*ast-impact trace*",
            "tests/web/test_b.py:",
            "*pkg.core.a*",
            "*--[[]import[]]-->*pkg.web.b*",
            "*--[[]*[]]--> tests/web/test_b.py*",
        ]
    )

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert "top_hubs" in payload
    assert isinstance(payload["top_hubs"], list)
    assert len(payload["top_hubs"]) >= 1
    assert {"node", "count", "edge_kind"} <= set(payload["top_hubs"][0].keys())
    assert "traces" in payload
    assert "tests/web/test_b.py" in payload["traces"]
    assert payload["traces"]["tests/web/test_b.py"][-1]["target"] == "tests/web/test_b.py"
    assert payload["traces"]["tests/cli/test_c.py"] == [
        {
            "source": "extra_deps",
            "target": "tests/cli/test_c.py",
            "edge_kind": "extra_deps",
            "detail": "",
        }
    ]

    # 2. Suffix match without --impact-explain works independently
    res_suffix = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-trace=test_c.py",
    )
    assert res_suffix.ret == pytest.ExitCode.OK
    assert "ast-impact explanation" not in res_suffix.stdout.str()
    res_suffix.stdout.fnmatch_lines(
        [
            "*ast-impact trace*",
            "tests/cli/test_c.py:",
            "  extra_deps",
            "    --[extra_deps]--> tests/cli/test_c.py",
        ]
    )

    # 3. Unselected test prints '<target>: not selected'
    res_missing = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        "--impact-trace=tests/nonexistent/test_nope.py",
    )
    assert res_missing.ret == pytest.ExitCode.OK
    res_missing.stdout.fnmatch_lines(
        [
            "*ast-impact trace*",
            "tests/nonexistent/test_nope.py: not selected",
        ]
    )


def test_v04_boundaries_ignore_lazy_imports_and_stop_traversal_globs(
    pytester: pytest.Pytester,
) -> None:
    # 1. ignore_lazy_imports_in isolates lazy-imported subcommand handlers
    repo = _create_stagerail_style_repo(
        pytester.path,
        extra_pyproject=(
            "[tool.pytest_ast_impact.boundaries]\n"
            'ignore_lazy_imports_in = ["src/pkg/cli/serve.py"]\n'
        ),
    )
    _write(repo / "src" / "pkg" / "cli" / "__init__.py", "")
    _write(
        repo / "src" / "pkg" / "cli" / "serve.py",
        "def run_serve() -> str:\n"
        "    from pkg.dashboard.deps import DashboardDeps\n"
        "    return DashboardDeps().title()\n",
    )
    _write(
        repo / "tests" / "cli" / "test_serve.py",
        "from pkg.cli.serve import run_serve\n\ndef test_serve():\n    assert run_serve()\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add lazy-import cli serve dispatcher")

    _write(
        repo / "src" / "pkg" / "dashboard" / "deps.py",
        "class DashboardDeps:\n"
        "    def title(self) -> str:\n"
        "        return 'v2'\n\n"
        "def unused_helper() -> int:\n"
        "    return 1\n",
    )
    report_lazy = repo / "lazy_boundary.json"
    res_lazy = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_lazy}",
    )
    assert res_lazy.ret == pytest.ExitCode.OK
    res_lazy.assert_outcomes(passed=1)
    payload_lazy = json.loads(report_lazy.read_text(encoding="utf-8"))
    assert payload_lazy["selected_test_files"] == ["tests/dashboard/test_dashboard.py"]

    # 2. stop_traversal_globs stops src -> src outbound propagation while allowing direct tests
    _git(repo, "checkout", "--", "src/pkg/dashboard/deps.py")
    _write(
        repo / "pyproject.toml",
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n\n'
        "[tool.pytest_ast_impact.boundaries]\n"
        'stop_traversal_globs = ["src/pkg/cli/serve.py"]\n',
    )
    _write(
        repo / "src" / "pkg" / "cli" / "serve.py",
        "from pkg.dashboard.deps import DashboardDeps\n\n"
        "def run_serve() -> str:\n"
        "    return DashboardDeps().title()\n",
    )
    _write(
        repo / "src" / "pkg" / "cli" / "other.py",
        "from pkg.cli.serve import run_serve\n\n"
        "def invoke_other() -> str:\n    return run_serve()\n",
    )
    _write(
        repo / "tests" / "cli" / "test_other.py",
        "from pkg.cli.other import invoke_other\n\ndef test_other():\n    assert invoke_other()\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "configure stop_traversal_globs on cli/serve.py")

    _write(
        repo / "src" / "pkg" / "dashboard" / "deps.py",
        "class DashboardDeps:\n"
        "    def title(self) -> str:\n"
        "        return 'v3'\n\n"
        "def unused_helper() -> int:\n"
        "    return 1\n",
    )
    report_stop = repo / "stop_boundary.json"
    res_stop = pytester.runpytest(
        "-p",
        "no:ast_impact",
        "-p",
        "pytest_ast_impact.plugin",
        "--impacted-only",
        "--impact-base-ref=main",
        f"--impact-report={report_stop}",
    )
    assert res_stop.ret == pytest.ExitCode.OK
    res_stop.assert_outcomes(passed=2)
    payload_stop = json.loads(report_stop.read_text(encoding="utf-8"))
    assert payload_stop["selected_test_files"] == [
        "tests/cli/test_serve.py",
        "tests/dashboard/test_dashboard.py",
    ]
