from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from pytest_ast_impact.git_diff import (
    GitDiffError,
    get_changed_files,
    get_changed_lines,
    get_worktree_root,
    parse_unified_diff_hunks,
)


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


# --- parse_unified_diff_hunks tests ---


def test_parse_unified_diff_single_line_edit() -> None:
    diff = (
        "diff --git a/src/pkg/a.py b/src/pkg/a.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/pkg/a.py\n"
        "+++ b/src/pkg/a.py\n"
        "@@ -5 +5 @@ def foo():\n"
        "-    return 1\n"
        "+    return 2\n"
    )
    assert parse_unified_diff_hunks(diff) == {"src/pkg/a.py": frozenset({5})}


def test_parse_unified_diff_multi_line_hunk() -> None:
    diff = (
        "diff --git a/src/pkg/a.py b/src/pkg/a.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/pkg/a.py\n"
        "+++ b/src/pkg/a.py\n"
        "@@ -10,2 +10,3 @@ def foo():\n"
        "-    x = 1\n"
        "-    return x\n"
        "+    x = 1\n"
        "+    y = 2\n"
        "+    return x + y\n"
        "@@ -25 +26,2 @@ def bar():\n"
        "-    pass\n"
        "+    z = 3\n"
        "+    return z\n"
    )
    assert parse_unified_diff_hunks(diff) == {
        "src/pkg/a.py": frozenset({10, 11, 12, 26, 27}),
    }


def test_parse_unified_diff_pure_deletion() -> None:
    diff = (
        "diff --git a/src/pkg/a.py b/src/pkg/a.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/pkg/a.py\n"
        "+++ b/src/pkg/a.py\n"
        "@@ -11,2 +10,0 @@ def foo():\n"
        "-    unused = 1\n"
        "-    unused2 = 2\n"
        "@@ -1,2 +0,0 @@\n"
        "-# header 1\n"
        "-# header 2\n"
    )
    assert parse_unified_diff_hunks(diff) == {
        "src/pkg/a.py": frozenset({10, 11, 1}),
    }


def test_parse_unified_diff_added_deleted_and_binary_files() -> None:
    diff = (
        "diff --git a/src/pkg/new.py b/src/pkg/new.py\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/src/pkg/new.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def added():\n"
        "+    return 1\n"
        "diff --git a/src/pkg/old.py b/src/pkg/old.py\n"
        "deleted file mode 100644\n"
        "index 1111111..0000000\n"
        "--- a/src/pkg/old.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-def removed():\n"
        "-    return 1\n"
        "diff --git a/src/pkg/bin.py b/src/pkg/bin.py\n"
        "index 1111111..2222222 100644\n"
        "Binary files a/src/pkg/bin.py and b/src/pkg/bin.py differ\n"
    )
    assert parse_unified_diff_hunks(diff) == {
        "src/pkg/new.py": None,
        "src/pkg/old.py": None,
        "src/pkg/bin.py": None,
    }


def test_parse_unified_diff_multiple_files_quoted_and_hunk_content_markers() -> None:
    diff = (
        'diff --git "a/src/pkg/my \\"quoted\\" file.py" "b/src/pkg/my \\"quoted\\" file.py"\n'
        "index 1111111..2222222 100644\n"
        '--- "a/src/pkg/my \\"quoted\\" file.py"\n'
        '+++ "b/src/pkg/my \\"quoted\\" file.py"\n'
        "@@ -2 +2 @@\n"
        "--- not a header\n"
        "+++ also not a header\n"
        "diff --git a/src/pkg/caf\\303\\251.py b/src/pkg/caf\\303\\251.py\n"
        "index 1111111..2222222 100644\n"
        '--- "a/src/pkg/caf\\303\\251.py"\n'
        '+++ "b/src/pkg/caf\\303\\251.py"\n'
        "@@ -4,0 +5,2 @@\n"
        "+x = 1\n"
        "+y = 2\n"
    )
    assert parse_unified_diff_hunks(diff) == {
        'src/pkg/my "quoted" file.py': frozenset({2}),
        "src/pkg/café.py": frozenset({5, 6}),
    }


def test_parse_unified_diff_empty_input() -> None:
    assert parse_unified_diff_hunks("") == {}


# --- get_changed_lines tests ---


def test_get_changed_lines_committed_and_unstaged_edits_in_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "main-repo")
    (repo / "src" / "pkg" / "a.py").write_text(
        "def f1():\n    return 1\n\ndef f2():\n    return 2\n",
        encoding="utf-8",
    )
    _git(repo, "commit", "-am", "add f1 and f2")

    worktree = (tmp_path / "agent-worktree").resolve()
    _git(repo, "worktree", "add", "-b", "agent-branch", str(worktree))

    # Upstream commit on main after branch point should be ignored
    (repo / "src" / "pkg" / "b.py").write_text("VALUE = 999\n", encoding="utf-8")
    _git(repo, "commit", "-am", "upstream main edit")

    # Committed edit in worktree: insert 2 extra lines inside f1 (shifts f2 down by 2)
    (worktree / "src" / "pkg" / "a.py").write_text(
        "def f1():\n    x = 10\n    y = 20\n    return x + y\n\ndef f2():\n    return 2\n",
        encoding="utf-8",
    )
    _git(worktree, "commit", "-am", "committed edit to f1")

    # Unstaged edit in worktree: modify return line of f2 (which is now line 7 on disk!)
    (worktree / "src" / "pkg" / "a.py").write_text(
        "def f1():\n    x = 10\n    y = 20\n    return x + y\n\ndef f2():\n    return 200\n",
        encoding="utf-8",
    )

    changed_lines = get_changed_lines(base_ref="main", cwd=worktree / "src")
    a_path = (worktree / "src" / "pkg" / "a.py").resolve()
    assert set(changed_lines.keys()) == {a_path}
    # Lines 2, 3, 4 are changed in f1, and line 7 is changed in f2
    assert changed_lines[a_path] == frozenset({2, 3, 4, 7})


def test_get_changed_lines_untracked_deleted_and_pure_deletion(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "src" / "pkg" / "a.py").write_text(
        "def f():\n    a = 1\n    b = 2\n    return a\n",
        encoding="utf-8",
    )
    _git(repo, "commit", "-am", "add f")

    # Pure deletion inside f(): remove line 3 (`    b = 2`)
    (repo / "src" / "pkg" / "a.py").write_text(
        "def f():\n    a = 1\n    return a\n",
        encoding="utf-8",
    )

    # Deleted .py file
    (repo / "src" / "pkg" / "b.py").unlink()

    # Untracked new .py file and untracked non-.py file
    untracked_py = repo / "src" / "pkg" / "untracked.py"
    untracked_py.write_text("X = 1\n", encoding="utf-8")
    (repo / "README.txt").write_text("ignored non-py\n", encoding="utf-8")

    changed_lines = get_changed_lines(base_ref="main", cwd=repo)
    a_path = (repo / "src" / "pkg" / "a.py").resolve()
    b_path = (repo / "src" / "pkg" / "b.py").resolve(strict=False)
    assert changed_lines == {
        a_path: frozenset({2, 3}),
        b_path: None,
        untracked_py.resolve(): None,
    }


def test_get_changed_lines_raises_on_invalid_ref(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    with pytest.raises(GitDiffError, match="nonexistent-ref"):
        get_changed_lines(base_ref="nonexistent-ref", cwd=repo)
