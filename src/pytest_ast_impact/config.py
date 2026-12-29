"""Configuration loading, impact plan models, and invalidation rule matching."""

from __future__ import annotations

import functools
import os
import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

SelectionMode = Literal["disabled", "filtered", "full_fallback"]

DEFAULT_BASE_REF = "origin/main"
DEFAULT_SRC_ROOTS: tuple[str, ...] = ("src",)
DEFAULT_TEST_ROOTS: tuple[str, ...] = ("tests",)
DEFAULT_GLOBAL_INVALIDATORS: tuple[str, ...] = (
    "pyproject.toml",
    "poetry.lock",
    "uv.lock",
    "conftest.py",
)

PRUNED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".tox",
        ".nox",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "build",
        "dist",
    }
)

_GLOB_CHARS = frozenset("*?[")


def iter_python_files(root: Path) -> Iterator[Path]:
    """Yield resolved `.py` files under `root`, pruning VCS, venv, and cache directories."""
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in PRUNED_DIRS and not d.endswith(".egg-info")]
        base = Path(dirpath)
        for filename in filenames:
            if filename.endswith(".py"):
                yield (base / filename).resolve()


class ConfigError(ValueError):
    """Raised when `[tool.pytest_ast_impact]` configuration is invalid."""


@dataclass(frozen=True)
class PluginConfig:
    """Configuration for `pytest-ast-impact` loaded from `pyproject.toml`."""

    base_ref: str = DEFAULT_BASE_REF
    src_roots: tuple[str, ...] = DEFAULT_SRC_ROOTS
    test_roots: tuple[str, ...] = DEFAULT_TEST_ROOTS
    global_invalidators: tuple[str, ...] = DEFAULT_GLOBAL_INVALIDATORS
    fallback_globs: tuple[str, ...] = ()
    extra_deps: dict[str, tuple[str, ...]] = field(default_factory=dict)
    empty_exit_zero: bool = True


@dataclass(frozen=True)
class ImpactPlan:
    """Immutable result of impact analysis for a pytest session."""

    mode: SelectionMode
    base_ref: str
    worktree_root: Path | None = None
    changed_files: frozenset[Path] = field(default_factory=frozenset)
    selected_test_files: frozenset[Path] | None = None
    fallback_reason: str | None = None
    analysis_ms: int = 0


def _parse_str_tuple(raw: Any, key: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError(f"Expected list of strings for '{key}' in [tool.pytest_ast_impact].")
    return tuple(raw)


def _parse_extra_deps(raw: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        raise ConfigError("Expected table for 'extra_deps' in [tool.pytest_ast_impact].")
    parsed: dict[str, tuple[str, ...]] = {}
    for src_glob, targets in raw.items():
        if not isinstance(src_glob, str):
            raise ConfigError("Keys in 'extra_deps' must be strings.")
        if isinstance(targets, str):
            parsed[src_glob] = (targets,)
        elif isinstance(targets, list) and all(isinstance(t, str) for t in targets):
            parsed[src_glob] = tuple(targets)
        else:
            raise ConfigError(f"Expected string or list of strings for extra_deps['{src_glob}'].")
    return parsed


def load_config(worktree_root: Path) -> PluginConfig:
    """Load `[tool.pytest_ast_impact]` from `<worktree_root>/pyproject.toml` if present."""
    pyproject_path = worktree_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return PluginConfig()

    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Failed to parse pyproject.toml: {exc}") from exc

    tool_section = data.get("tool")
    if not isinstance(tool_section, dict):
        return PluginConfig()

    section = tool_section.get("pytest_ast_impact")
    if section is None:
        return PluginConfig()
    if not isinstance(section, dict):
        raise ConfigError("Expected [tool.pytest_ast_impact] to be a TOML table.")

    base_ref = section.get("base_ref", DEFAULT_BASE_REF)
    if not isinstance(base_ref, str) or not base_ref.strip():
        raise ConfigError("Expected non-empty string for 'base_ref' in [tool.pytest_ast_impact].")

    empty_exit_zero = section.get("empty_exit_zero", True)
    if not isinstance(empty_exit_zero, bool):
        raise ConfigError("Expected boolean for 'empty_exit_zero' in [tool.pytest_ast_impact].")

    src_roots = (
        _parse_str_tuple(section["src_roots"], "src_roots")
        if "src_roots" in section
        else DEFAULT_SRC_ROOTS
    )
    test_roots = (
        _parse_str_tuple(section["test_roots"], "test_roots")
        if "test_roots" in section
        else DEFAULT_TEST_ROOTS
    )
    global_invalidators = (
        _parse_str_tuple(section["global_invalidators"], "global_invalidators")
        if "global_invalidators" in section
        else DEFAULT_GLOBAL_INVALIDATORS
    )
    fallback_globs = (
        _parse_str_tuple(section["fallback_globs"], "fallback_globs")
        if "fallback_globs" in section
        else ()
    )
    extra_deps = _parse_extra_deps(section["extra_deps"]) if "extra_deps" in section else {}

    return PluginConfig(
        base_ref=base_ref,
        src_roots=src_roots,
        test_roots=test_roots,
        global_invalidators=global_invalidators,
        fallback_globs=fallback_globs,
        extra_deps=extra_deps,
        empty_exit_zero=empty_exit_zero,
    )


def _normalize_posix(value: str) -> str:
    normalized = value.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


@functools.lru_cache(maxsize=512)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    norm = _normalize_posix(pattern)
    regex_parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        if norm[i : i + 3] == "**/":
            regex_parts.append("(?:.+/)?")
            i += 3
        elif norm[i : i + 2] == "**":
            regex_parts.append(".*")
            i += 2
        elif norm[i] == "*":
            regex_parts.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            regex_parts.append("[^/]")
            i += 1
        else:
            regex_parts.append(re.escape(norm[i]))
            i += 1
    regex_parts.append("$")
    return re.compile("".join(regex_parts))


def match_glob(rel_posix: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob supporting `**`, `*`, and `?`."""
    return _compile_glob(pattern).match(_normalize_posix(rel_posix)) is not None


def _relative_posix(path: Path, worktree_root: Path) -> str:
    try:
        return path.relative_to(worktree_root).as_posix()
    except ValueError:
        return path.as_posix()


def _has_glob_chars(pattern: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in pattern)


def find_fallback_reason(
    changed_files: frozenset[Path],
    worktree_root: Path,
    cfg: PluginConfig,
) -> str | None:
    """Return a human-readable fallback reason if any changed file invalidates filtering."""
    resolved_root = worktree_root.resolve()
    sorted_files = sorted(changed_files, key=lambda p: _relative_posix(p, resolved_root))

    for changed in sorted_files:
        rel_posix = _relative_posix(changed, resolved_root)
        for invalidator in cfg.global_invalidators:
            norm_inv = _normalize_posix(invalidator)
            if "/" not in norm_inv and not _has_glob_chars(norm_inv):
                if changed.name == norm_inv:
                    return f"global invalidator modified: {rel_posix}"
            elif match_glob(rel_posix, norm_inv):
                return f"global invalidator '{invalidator}' matched: {rel_posix}"

    for changed in sorted_files:
        rel_posix = _relative_posix(changed, resolved_root)
        for pattern in cfg.fallback_globs:
            if match_glob(rel_posix, pattern):
                return f"fallback glob '{pattern}' matched: {rel_posix}"

    return None


def _static_prefix_dir(worktree_root: Path, pattern: str) -> Path:
    parts = _normalize_posix(pattern).split("/")
    static_parts: list[str] = []
    for part in parts:
        if _has_glob_chars(part):
            break
        static_parts.append(part)
    if not static_parts:
        return worktree_root
    return worktree_root.joinpath(*static_parts)


def resolve_extra_deps(
    changed_files: frozenset[Path],
    worktree_root: Path,
    cfg: PluginConfig,
) -> set[Path]:
    """Return resolved existing `.py` test files triggered via `extra_deps` rules."""
    if not cfg.extra_deps or not changed_files:
        return set()

    resolved_root = worktree_root.resolve()
    changed_rel_paths = [_relative_posix(p, resolved_root) for p in changed_files]
    selected: set[Path] = set()

    for source_glob, target_patterns in cfg.extra_deps.items():
        if not any(match_glob(rel, source_glob) for rel in changed_rel_paths):
            continue

        for target in target_patterns:
            norm_target = _normalize_posix(target)
            if not _has_glob_chars(norm_target):
                candidate = (resolved_root / norm_target).resolve()
                if candidate.is_file() and candidate.suffix == ".py":
                    selected.add(candidate)
                elif candidate.is_dir():
                    for py_file in iter_python_files(candidate):
                        if py_file.name not in {"conftest.py", "__init__.py"}:
                            selected.add(py_file)
                continue

            search_base = _static_prefix_dir(resolved_root, norm_target)
            if not search_base.exists():
                continue
            if search_base.is_file():
                rel = _relative_posix(search_base.resolve(), resolved_root)
                if search_base.suffix == ".py" and match_glob(rel, norm_target):
                    selected.add(search_base.resolve())
                continue

            for py_file in iter_python_files(search_base):
                if py_file.name in {"conftest.py", "__init__.py"}:
                    continue
                if match_glob(_relative_posix(py_file, resolved_root), norm_target):
                    selected.add(py_file)

    return selected
