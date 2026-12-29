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
