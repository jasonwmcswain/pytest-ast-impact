"""Worktree-safe Git change detection using `git merge-base` and null-delimited diffs."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_C_ESCAPES: dict[str, int] = {
    '"': ord('"'),
    "\\": ord("\\"),
    "a": ord("\a"),
    "b": ord("\b"),
    "f": ord("\f"),
    "n": ord("\n"),
    "r": ord("\r"),
    "t": ord("\t"),
    "v": ord("\v"),
}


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


def _get_merge_base(base_ref: str, worktree_root: Path) -> str:
    merge_base_raw = _run_git(["merge-base", "HEAD", base_ref], cwd=worktree_root)
    merge_base = merge_base_raw.decode("utf-8", errors="replace").strip()
    if not merge_base:
        raise GitDiffError(f"Could not determine merge-base between HEAD and '{base_ref}'.")
    return merge_base


def _unquote_git_path(raw: str) -> str:
    """Decode a Git C-quoted path (e.g. `\"a/caf\\303\\251.py\"`) or return as-is."""
    if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
        return raw

    inner = raw[1:-1]
    buf = bytearray()
    i = 0
    length = len(inner)
    while i < length:
        ch = inner[i]
        if ch == "\\" and i + 1 < length:
            nxt = inner[i + 1]
            if nxt in _C_ESCAPES:
                buf.append(_C_ESCAPES[nxt])
                i += 2
                continue
            if i + 3 < length and all("0" <= c <= "7" for c in inner[i + 1 : i + 4]):
                buf.append(int(inner[i + 1 : i + 4], 8))
                i += 4
                continue
        buf.extend(ch.encode("utf-8", errors="surrogateescape"))
        i += 1
    return buf.decode("utf-8", errors="surrogateescape")


def _strip_diff_prefix(raw_path: str, prefix: str) -> str:
    path = _unquote_git_path(raw_path)
    if path.startswith(prefix):
        return path[len(prefix) :]
    return path


def _scan_quoted_token(text: str) -> tuple[str, str]:
    """Split a leading C-quoted token from `text`, returning `(token, remainder)`."""
    i = 1
    length = len(text)
    while i < length:
        if text[i] == "\\" and i + 1 < length:
            i += 2
            continue
        if text[i] == '"':
            return text[: i + 1], text[i + 1 :].lstrip(" ")
        i += 1
    return text, ""


def _parse_diff_git_fallback_path(rest: str) -> str | None:
    """Extract a relative path from the remainder of a `diff --git ...` header."""
    if not rest:
        return None

    if rest.startswith('"'):
        tok_a, rem = _scan_quoted_token(rest)
        tok_b = rem.strip()
        if tok_b:
            return _strip_diff_prefix(tok_b, "b/")
        return _strip_diff_prefix(tok_a, "a/")

    if rest.startswith("a/"):
        # With --no-renames, both sides are almost always identical (`a/<p> b/<p>`).
        mid = len(rest) // 2
        if (
            len(rest) % 2 == 1
            and rest[mid] == " "
            and rest[mid + 1 :].startswith("b/")
            and rest[2:mid] == rest[mid + 3 :]
        ):
            return rest[2:mid]
        if " b/" in rest:
            _, b_part = rest.split(" b/", 1)
            return _strip_diff_prefix(f"b/{b_part}", "b/")
    return None


def _parse_binary_files_path(line: str) -> str | None:
    body = line[len("Binary files ") : -len(" differ")]
    if " and " not in body:
        return None
    left, right = body.split(" and ", 1)
    if right != "/dev/null":
        return _strip_diff_prefix(right, "b/")
    if left != "/dev/null":
        return _strip_diff_prefix(left, "a/")
    return None


def parse_unified_diff_hunks(diff_text: str) -> dict[str, frozenset[int] | None]:
    """Parse `git diff --no-renames -U0` output into changed 1-indexed line numbers.

    Returns a mapping of relative POSIX path -> `frozenset[int]` of changed 1-indexed
    line numbers in the current file, or `None` when the whole file should be treated
    as dirty (added, deleted, binary, or unparseable).
    """
    result: dict[str, frozenset[int] | None] = {}

    has_file = False
    old_path: str | None = None
    new_path: str | None = None
    fallback_path: str | None = None
    is_whole_file = False
    lines: set[int] = set()
    old_rem = 0
    new_rem = 0

    def _flush() -> None:
        nonlocal has_file, old_path, new_path, fallback_path, is_whole_file, lines
        if not has_file:
            return
        target = new_path or old_path or fallback_path
        if target is not None:
            value: frozenset[int] | None = (
                None if (is_whole_file or not lines) else frozenset(lines)
            )
            if target in result:
                existing = result[target]
                result[target] = None if (existing is None or value is None) else (existing | value)
            else:
                result[target] = value
        has_file = False
        old_path = None
        new_path = None
        fallback_path = None
        is_whole_file = False
        lines = set()

    for line in diff_text.splitlines():
        if old_rem > 0 or new_rem > 0:
            if line.startswith("\\"):
                continue
            if line.startswith("-"):
                old_rem = max(0, old_rem - 1)
                continue
            if line.startswith("+"):
                new_rem = max(0, new_rem - 1)
                continue
            if line.startswith(" "):
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
                continue
            # Unexpected non-hunk line; reset counters and parse as header.
            old_rem = 0
            new_rem = 0

        if line.startswith("diff --git "):
            _flush()
            has_file = True
            fallback_path = _parse_diff_git_fallback_path(line[len("diff --git ") :])
            continue

        if line.startswith(("new file mode ", "deleted file mode ")):
            has_file = True
            is_whole_file = True
            continue

        if line.startswith("Binary files ") and line.endswith(" differ"):
            has_file = True
            is_whole_file = True
            if fallback_path is None:
                fallback_path = _parse_binary_files_path(line)
            continue

        if line.startswith("--- "):
            has_file = True
            raw_old = line[4:]
            if raw_old == "/dev/null":
                is_whole_file = True
            else:
                old_path = _strip_diff_prefix(raw_old, "a/")
            continue

        if line.startswith("+++ "):
            has_file = True
            raw_new = line[4:]
            if raw_new == "/dev/null":
                is_whole_file = True
            else:
                new_path = _strip_diff_prefix(raw_new, "b/")
            continue

        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match is not None:
            has_file = True
            old_count = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            new_start = int(hunk_match.group(3))
            new_count = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1
            old_rem = old_count
            new_rem = new_count
            if new_count == 0:
                if new_start == 0:
                    lines.add(1)
                else:
                    lines.add(new_start)
                    lines.add(new_start + 1)
            else:
                lines.update(range(new_start, new_start + new_count))

    _flush()
    return result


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
    merge_base = _get_merge_base(base_ref, worktree_root)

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


def get_changed_lines(
    base_ref: str = "origin/main",
    cwd: Path | None = None,
) -> dict[Path, frozenset[int] | None]:
    """Return changed 1-indexed line numbers per modified `.py` file in the worktree.

    Diffs `<merge_base>` directly against the current working tree so line numbers
    always match the file on disk even when a file has both committed and uncommitted
    edits. Untracked, newly added, deleted, and binary `.py` files map to `None`.
    """
    worktree_root = get_worktree_root(cwd=cwd)
    merge_base = _get_merge_base(base_ref, worktree_root)

    diff_raw = _run_git(
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--no-renames",
            "-U0",
            merge_base,
            "--",
            "*.py",
        ],
        cwd=worktree_root,
    )
    diff_text = diff_raw.decode("utf-8", errors="surrogateescape")
    parsed = parse_unified_diff_hunks(diff_text)

    changed_lines: dict[Path, frozenset[int] | None] = {
        (worktree_root / rel).resolve(strict=False): line_set for rel, line_set in parsed.items()
    }

    untracked_raw = _run_git(
        ["ls-files", "--others", "--exclude-standard", "-z"],
        cwd=worktree_root,
    )
    for rel in _parse_null_separated_paths(untracked_raw):
        if rel.endswith(".py"):
            changed_lines[(worktree_root / rel).resolve(strict=False)] = None

    return changed_lines
