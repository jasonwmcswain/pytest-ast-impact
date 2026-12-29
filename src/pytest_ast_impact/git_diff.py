"""Worktree-safe Git change detection using `git merge-base` and null-delimited diffs."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


class GitDiffError(RuntimeError):
    """Raised when Git metadata or merge-base diffs cannot be resolved."""


def _run_git(args: list[str], cwd: Path | None) -> bytes:
    git_exe = shutil.which("git")
    if git_exe is None:
        raise GitDiffError("git executable not found on PATH.")
    try:
        proc = subprocess.run(  # noqa: S603
            [git_exe, *args],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise GitDiffError(f"Failed to execute git {' '.join(args)}: {exc}") from exc

    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GitDiffError(
            f"git {' '.join(args)} failed (exit {proc.returncode})"
            + (f": {stderr}" if stderr else "")
        )
    return proc.stdout


def _parse_null_separated_paths(raw: bytes) -> list[str]:
    if not raw:
        return []
    return [
        entry.decode("utf-8", errors="surrogateescape") for entry in raw.split(b"\x00") if entry
    ]


def get_worktree_root(cwd: Path | None = None) -> Path:
    """Return the resolved root directory of the active Git worktree."""
    out = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    root_str = out.decode("utf-8", errors="surrogateescape").strip()
    if not root_str:
        raise GitDiffError("git rev-parse --show-toplevel returned an empty path.")
    return Path(root_str).resolve()


def get_changed_files(
    base_ref: str = "origin/main",
    cwd: Path | None = None,
) -> tuple[Path, frozenset[Path]]:
    """Return `(worktree_root, changed_files)` for the active Git worktree.

    Combines:
    1. Committed changes since `git merge-base HEAD <base_ref>`
    2. Staged and unstaged modifications against `HEAD`
    3. Untracked non-ignored files

    All returned paths are normalized relative to the resolved `worktree_root`,
    retaining deleted and non-Python paths for downstream invalidation checks.
    """
    worktree_root = get_worktree_root(cwd=cwd)

    merge_base_raw = _run_git(["merge-base", "HEAD", base_ref], cwd=worktree_root)
    merge_base = merge_base_raw.decode("utf-8", errors="replace").strip()
    if not merge_base:
        raise GitDiffError(f"Could not determine merge-base between HEAD and '{base_ref}'.")

    branch_diff_raw = _run_git(
        ["diff", "--no-renames", "--name-only", "-z", f"{merge_base}...HEAD"],
        cwd=worktree_root,
    )
    working_diff_raw = _run_git(
        ["diff", "--no-renames", "--name-only", "-z", "HEAD"],
        cwd=worktree_root,
    )
    untracked_raw = _run_git(
        ["ls-files", "--others", "--exclude-standard", "-z"],
        cwd=worktree_root,
    )

    rel_paths = (
        _parse_null_separated_paths(branch_diff_raw)
        + _parse_null_separated_paths(working_diff_raw)
        + _parse_null_separated_paths(untracked_raw)
    )

    changed = frozenset((worktree_root / rel).resolve(strict=False) for rel in rel_paths)
    return worktree_root, changed
