from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from pytest_ast_impact.git_diff import GitDiffError, get_changed_files, get_worktree_root


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "src" / "pkg" / "b.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo.resolve()


def test_get_worktree_root_from_nested_subdirectory(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    nested = repo / "src" / "pkg"
    assert get_worktree_root(nested) == repo


def test_worktree_isolation_ignores_later_main_commits(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "main-repo")
    worktree = (tmp_path / "agent-worktree").resolve()
    _git(repo, "worktree", "add", "-b", "agent-branch", str(worktree))

    # Upstream commit lands on main AFTER worktree branched
    (repo / "src" / "pkg" / "b.py").write_text("VALUE = 200\n", encoding="utf-8")
    _git(repo, "commit", "-am", "upstream change on main")

    # Agent commits a separate change inside the worktree
    (worktree / "src" / "pkg" / "a.py").write_text("VALUE = 10\n", encoding="utf-8")
    _git(worktree, "commit", "-am", "agent change on branch")

    root, changed = get_changed_files(base_ref="main", cwd=worktree / "src")
    assert root == worktree
    assert changed == frozenset({(worktree / "src" / "pkg" / "a.py").resolve()})


def test_detects_staged_unstaged_and_untracked_files(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")

    # Staged edit
    (repo / "src" / "pkg" / "a.py").write_text("VALUE = 11\n", encoding="utf-8")
    _git(repo, "add", "src/pkg/a.py")

    # Unstaged edit
    (repo / "src" / "pkg" / "b.py").write_text("VALUE = 22\n", encoding="utf-8")

    # Untracked new file
    new_test = repo / "tests" / "test_new.py"
    new_test.parent.mkdir(parents=True)
    new_test.write_text("def test_ok(): assert True\n", encoding="utf-8")

    # Ignored file should not appear
    (repo / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    (repo / "ignored.py").write_text("x = 1\n", encoding="utf-8")

    root, changed = get_changed_files(base_ref="main", cwd=repo)
    assert root == repo
    assert changed == frozenset(
        {
            (repo / "src" / "pkg" / "a.py").resolve(),
            (repo / "src" / "pkg" / "b.py").resolve(),
            new_test.resolve(),
            (repo / ".gitignore").resolve(),
        }
    )


def test_retains_deleted_files_and_non_python_files(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "migrations").mkdir()
    (repo / "migrations" / "001.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (repo / "src" / "pkg" / "a.py").unlink()

    _, changed = get_changed_files(base_ref="main", cwd=repo)
    deleted_a = (repo / "src" / "pkg" / "a.py").resolve(strict=False)
    migration = (repo / "migrations" / "001.sql").resolve()
    assert not deleted_a.exists()
    assert deleted_a in changed
    assert migration in changed


def test_handles_filenames_with_spaces(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    spaced = repo / "tests" / "my test file.py"
    spaced.parent.mkdir(parents=True)
    spaced.write_text("def test_space(): assert True\n", encoding="utf-8")

    _, changed = get_changed_files(base_ref="main", cwd=repo)
    assert spaced.resolve() in changed


def test_raises_git_diff_error_outside_git_repo(tmp_path: Path) -> None:
    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()
    with pytest.raises(GitDiffError):
        get_changed_files(base_ref="main", cwd=non_repo)


def test_raises_git_diff_error_on_unknown_base_ref(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    with pytest.raises(GitDiffError, match="nonexistent-ref"):
        get_changed_files(base_ref="nonexistent-ref", cwd=repo)


def test_raises_git_diff_error_when_no_common_ancestor(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "--orphan", "orphan-branch")
    _git(repo, "rm", "-rf", ".")
    (repo / "other.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "other.py")
    _git(repo, "commit", "-m", "orphan commit")

    with pytest.raises(GitDiffError):
        get_changed_files(base_ref="main", cwd=repo)


def test_renamed_file_includes_both_old_and_new_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-b", "rename-branch")
    _git(repo, "mv", "src/pkg/a.py", "src/pkg/a_renamed.py")
    _git(repo, "commit", "-m", "rename a.py")

    # Also test a staged rename in the working tree
    _git(repo, "mv", "src/pkg/b.py", "src/pkg/b_renamed.py")

    _, changed = get_changed_files(base_ref="main", cwd=repo)
    assert (repo / "src" / "pkg" / "a.py").resolve(strict=False) in changed
    assert (repo / "src" / "pkg" / "a_renamed.py").resolve() in changed
    assert (repo / "src" / "pkg" / "b.py").resolve(strict=False) in changed
    assert (repo / "src" / "pkg" / "b_renamed.py").resolve() in changed
