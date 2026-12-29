"""Configuration loading, impact plan models, and invalidation rule matching."""

from __future__ import annotations

import functools
import os
import re
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from pytest_ast_impact.di.base import GeneratedBindings

SelectionMode = Literal["disabled", "filtered", "full_fallback"]
SubtypePropagation = Literal["direct", "transitive", "off"]

DEFAULT_BASE_REF = "origin/main"
DEFAULT_SRC_ROOTS: tuple[str, ...] = ("src",)
DEFAULT_TEST_ROOTS: tuple[str, ...] = ("tests",)
DEFAULT_TEST_FILE_GLOBS: tuple[str, ...] = ("test_*.py", "*_test.py")
DEFAULT_GLOBAL_INVALIDATORS: tuple[str, ...] = (
    "pyproject.toml",
    "poetry.lock",
    "uv.lock",
    "conftest.py",
)
DEFAULT_IGNORED_BASES: tuple[str, ...] = (
    "object",
    "abc.ABC",
    "typing.Protocol",
    "typing.Generic",
    "enum.Enum",
    "builtins.Exception",
    "pydantic.BaseModel",
)
DEFAULT_SYNC_CONFIG_GLOBS: tuple[str, ...] = (
    "config/**/*.toml",
    "config/**/*.json",
    "config/**/*.yaml",
    "config/**/*.yml",
    "config/**/*.ini",
)
DEFAULT_SYNC_SCANNERS: tuple[str, ...] = (
    "string_refs",
    "entry_points",
    "config_files",
)
DEFAULT_BINDINGS_FILE = ".ast-impact-bindings.toml"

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
class DIConfig:
    """Configuration for `[tool.pytest_ast_impact.di]`."""

    enabled: bool = True
    adapters: tuple[str, ...] = ("auto",)
    ignored_bases: tuple[str, ...] = DEFAULT_IGNORED_BASES
    extra_ignored_bases: tuple[str, ...] = ()
    container_modules: tuple[str, ...] = ()
    max_fanout_warn: int = 50
    bindings_file: str = DEFAULT_BINDINGS_FILE
    sync_config_globs: tuple[str, ...] = DEFAULT_SYNC_CONFIG_GLOBS
    sync_scanners: tuple[str, ...] = DEFAULT_SYNC_SCANNERS
    subtype_propagation: SubtypePropagation = "direct"
    prune_sibling_subtypes: bool = True

    @property
    def effective_ignored_bases(self) -> frozenset[str]:
        """Return the combined set of ignored base class identifiers."""
        return frozenset(self.ignored_bases) | frozenset(self.extra_ignored_bases)


@dataclass(frozen=True)
class BoundariesConfig:
    """Configuration for `[tool.pytest_ast_impact.boundaries]`."""

    stop_traversal_globs: tuple[str, ...] = ()
    ignore_lazy_imports_in: tuple[str, ...] = ()


@dataclass(frozen=True)
class DIReportSummary:
    """Summary of DI adapter activity for explain and JSON report output."""

    enabled: bool
    adapters: tuple[str, ...]
    bindings_file_loaded: bool
    edges_indexed: int
    edges_traversed: int
    traversed_edges: tuple[str, ...] = ()


@dataclass(frozen=True)
class TraceStep:
    """Single directed dependency hop in a test selection provenance trace."""

    source: str
    target: str
    edge_kind: str
    detail: str = ""


@dataclass(frozen=True)
class HubStat:
    """Fan-out statistic for a module or DI edge appearing in selected test traces."""

    node: str
    count: int
    edge_kind: str = ""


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
    strict_init_ancestors: bool = False
    test_file_globs: tuple[str, ...] = DEFAULT_TEST_FILE_GLOBS
    symbol_level_diff: bool = True
    di: DIConfig = field(default_factory=DIConfig)
    boundaries: BoundariesConfig = field(default_factory=BoundariesConfig)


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
    di: DIReportSummary | None = None
    unmatched_sync_configs: tuple[str, ...] = ()
    traces: Mapping[str, tuple[TraceStep, ...]] = field(default_factory=dict)
    top_hubs: tuple[HubStat, ...] = ()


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


def _parse_subtype_propagation(raw: Any) -> SubtypePropagation:
    if raw == "direct":
        return "direct"
    if raw == "transitive":
        return "transitive"
    if raw == "off":
        return "off"
    raise ConfigError(
        "Expected 'direct', 'transitive', or 'off' for 'subtype_propagation' "
        "in [tool.pytest_ast_impact.di]."
    )


def _parse_di_config(raw: Any) -> DIConfig:
    if not isinstance(raw, dict):
        raise ConfigError("Expected table for 'di' in [tool.pytest_ast_impact].")

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("Expected boolean for 'enabled' in [tool.pytest_ast_impact.di].")

    adapters = _parse_str_tuple(raw["adapters"], "di.adapters") if "adapters" in raw else ("auto",)
    ignored_bases = (
        _parse_str_tuple(raw["ignored_bases"], "di.ignored_bases")
        if "ignored_bases" in raw
        else DEFAULT_IGNORED_BASES
    )
    extra_ignored_bases = (
        _parse_str_tuple(raw["extra_ignored_bases"], "di.extra_ignored_bases")
        if "extra_ignored_bases" in raw
        else ()
    )
    container_modules = (
        _parse_str_tuple(raw["container_modules"], "di.container_modules")
        if "container_modules" in raw
        else ()
    )

    max_fanout_warn = raw.get("max_fanout_warn", 50)
    if (
        isinstance(max_fanout_warn, bool)
        or not isinstance(max_fanout_warn, int)
        or max_fanout_warn < 0
    ):
        raise ConfigError(
            "Expected non-negative integer for 'max_fanout_warn' in [tool.pytest_ast_impact.di]."
        )

    bindings_file = raw.get("bindings_file", DEFAULT_BINDINGS_FILE)
    if not isinstance(bindings_file, str):
        raise ConfigError("Expected string for 'bindings_file' in [tool.pytest_ast_impact.di].")

    sync_config_globs = (
        _parse_str_tuple(raw["sync_config_globs"], "di.sync_config_globs")
        if "sync_config_globs" in raw
        else DEFAULT_SYNC_CONFIG_GLOBS
    )
    sync_scanners = (
        _parse_str_tuple(raw["sync_scanners"], "di.sync_scanners")
        if "sync_scanners" in raw
        else DEFAULT_SYNC_SCANNERS
    )
    subtype_propagation = _parse_subtype_propagation(raw.get("subtype_propagation", "direct"))
    prune_sibling_subtypes = raw.get("prune_sibling_subtypes", True)
    if not isinstance(prune_sibling_subtypes, bool):
        raise ConfigError(
            "Expected boolean for 'prune_sibling_subtypes' in [tool.pytest_ast_impact.di]."
        )

    return DIConfig(
        enabled=enabled,
        adapters=adapters,
        ignored_bases=ignored_bases,
        extra_ignored_bases=extra_ignored_bases,
        container_modules=container_modules,
        max_fanout_warn=max_fanout_warn,
        bindings_file=bindings_file,
        sync_config_globs=sync_config_globs,
        sync_scanners=sync_scanners,
        subtype_propagation=subtype_propagation,
        prune_sibling_subtypes=prune_sibling_subtypes,
    )


def _parse_boundaries_config(raw: Any) -> BoundariesConfig:
    if not isinstance(raw, dict):
        raise ConfigError("Expected table for 'boundaries' in [tool.pytest_ast_impact].")

    stop_traversal_globs = (
        _parse_str_tuple(raw["stop_traversal_globs"], "boundaries.stop_traversal_globs")
        if "stop_traversal_globs" in raw
        else ()
    )
    ignore_lazy_imports_in = (
        _parse_str_tuple(raw["ignore_lazy_imports_in"], "boundaries.ignore_lazy_imports_in")
        if "ignore_lazy_imports_in" in raw
        else ()
    )
    return BoundariesConfig(
        stop_traversal_globs=stop_traversal_globs,
        ignore_lazy_imports_in=ignore_lazy_imports_in,
    )


def _parse_bindings_mapping(raw: Any, section_name: str) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        raise ConfigError(f"Expected table for '[{section_name}]' in bindings file.")
    parsed: dict[str, tuple[str, ...]] = {}
    for key, targets in raw.items():
        if not isinstance(key, str):
            raise ConfigError(f"Keys in '[{section_name}]' must be strings.")
        if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
            raise ConfigError(
                f"Expected list of strings for {section_name}['{key}'] in bindings file."
            )
        parsed[key] = tuple(targets)
    return parsed


def load_generated_bindings(
    worktree_root: Path,
    cfg: DIConfig,
) -> tuple[GeneratedBindings, bool]:
    """Load Layer 2 `.ast-impact-bindings.toml` when DI and bindings_file are enabled."""
    from pytest_ast_impact.di.base import GeneratedBindings

    if not cfg.enabled or not cfg.bindings_file.strip():
        return (GeneratedBindings(), False)

    bindings_path = worktree_root / cfg.bindings_file
    if not bindings_path.is_file():
        return (GeneratedBindings(), False)

    try:
        data = tomllib.loads(bindings_path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Failed to parse bindings file '{cfg.bindings_file}': {exc}") from exc

    schema_version = data.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        raise ConfigError(
            f"Unsupported or missing 'schema_version' in '{cfg.bindings_file}': "
            f"expected 1, got {schema_version!r}."
        )

    module_bindings = (
        _parse_bindings_mapping(data["module_bindings"], "module_bindings")
        if "module_bindings" in data
        else {}
    )
    file_deps = (
        _parse_bindings_mapping(data["file_deps"], "file_deps") if "file_deps" in data else {}
    )

    return (GeneratedBindings(module_bindings=module_bindings, file_deps=file_deps), True)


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

    strict_init_ancestors = section.get("strict_init_ancestors", False)
    if not isinstance(strict_init_ancestors, bool):
        raise ConfigError(
            "Expected boolean for 'strict_init_ancestors' in [tool.pytest_ast_impact]."
        )

    symbol_level_diff = section.get("symbol_level_diff", True)
    if not isinstance(symbol_level_diff, bool):
        raise ConfigError("Expected boolean for 'symbol_level_diff' in [tool.pytest_ast_impact].")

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
    test_file_globs = (
        _parse_str_tuple(section["test_file_globs"], "test_file_globs")
        if "test_file_globs" in section
        else DEFAULT_TEST_FILE_GLOBS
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
    di = _parse_di_config(section["di"]) if "di" in section else DIConfig()
    boundaries = (
        _parse_boundaries_config(section["boundaries"])
        if "boundaries" in section
        else BoundariesConfig()
    )

    return PluginConfig(
        base_ref=base_ref,
        src_roots=src_roots,
        test_roots=test_roots,
        global_invalidators=global_invalidators,
        fallback_globs=fallback_globs,
        extra_deps=extra_deps,
        empty_exit_zero=empty_exit_zero,
        strict_init_ancestors=strict_init_ancestors,
        test_file_globs=test_file_globs,
        symbol_level_diff=symbol_level_diff,
        di=di,
        boundaries=boundaries,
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


def is_test_file(
    path: Path,
    worktree_root: Path,
    test_file_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS,
) -> bool:
    """Return True if `path` is a `.py` test module matching `test_file_globs`."""
    if path.suffix != ".py" or path.name in {"conftest.py", "__init__.py"}:
        return False
    resolved_root = worktree_root.resolve()
    resolved_path = path.resolve() if path.is_absolute() else (resolved_root / path).resolve()
    rel_posix = _relative_posix(resolved_path, resolved_root)
    for pattern in test_file_globs:
        norm_pattern = _normalize_posix(pattern)
        if "/" not in norm_pattern:
            if match_glob(path.name, norm_pattern):
                return True
        elif match_glob(rel_posix, norm_pattern):
            return True
    return False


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
                        if is_test_file(py_file, resolved_root, cfg.test_file_globs):
                            selected.add(py_file)
                continue

            search_base = _static_prefix_dir(resolved_root, norm_target)
            if not search_base.exists():
                continue
            if search_base.is_file():
                resolved_base = search_base.resolve()
                rel = _relative_posix(resolved_base, resolved_root)
                if is_test_file(resolved_base, resolved_root, cfg.test_file_globs) and match_glob(
                    rel, norm_target
                ):
                    selected.add(resolved_base)
                continue

            for py_file in iter_python_files(search_base):
                if not is_test_file(py_file, resolved_root, cfg.test_file_globs):
                    continue
                if match_glob(_relative_posix(py_file, resolved_root), norm_target):
                    selected.add(py_file)

    return selected
