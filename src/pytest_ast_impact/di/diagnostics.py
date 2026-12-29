"""Diagnostics for DI sync configuration coverage."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from pytest_ast_impact.config import DIConfig, match_glob
from pytest_ast_impact.di.base import GeneratedBindings


def _relative_posix(path: Path, resolved_root: Path) -> str:
    try:
        return path.relative_to(resolved_root).as_posix()
    except ValueError:
        if path.is_absolute():
            try:
                return path.resolve().relative_to(resolved_root).as_posix()
            except ValueError:
                return path.as_posix()
        return path.as_posix()


def find_unmatched_sync_configs(
    changed_files: frozenset[Path],
    worktree_root: Path,
    di_cfg: DIConfig,
    generated_bindings: GeneratedBindings | None,
    extra_deps: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """Return sorted worktree-relative POSIX paths matching `sync_config_globs` with 0 refs."""
    if not di_cfg.enabled or not di_cfg.sync_config_globs or not changed_files:
        return ()

    resolved_root = worktree_root.resolve()
    rel_paths = sorted({_relative_posix(path, resolved_root) for path in changed_files})
    file_deps_globs = tuple(generated_bindings.file_deps) if generated_bindings is not None else ()
    extra_deps_globs = tuple(extra_deps)

    unmatched: list[str] = []
    for rel_posix in rel_paths:
        if not any(match_glob(rel_posix, pattern) for pattern in di_cfg.sync_config_globs):
            continue
        if any(match_glob(rel_posix, pattern) for pattern in file_deps_globs):
            continue
        if any(match_glob(rel_posix, pattern) for pattern in extra_deps_globs):
            continue
        unmatched.append(rel_posix)

    return tuple(unmatched)


def format_unmatched_sync_config_notes(unmatched: Sequence[str]) -> list[str]:
    """Format human-readable `--impact-explain` diagnostic notes for unmatched sync configs."""
    return [
        f"sync_config_globs matched {rel_posix} but 0 DI bindings referenced it — "
        "consider extra_deps if static tests should run"
        for rel_posix in unmatched
    ]
