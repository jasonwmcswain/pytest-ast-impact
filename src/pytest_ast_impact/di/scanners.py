"""Layer 2 static scanners for automated DI binding discovery (`pytest-ast-impact-sync`)."""

from __future__ import annotations

import ast
import configparser
import json
import logging
import os
import re
import tomllib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pytest_ast_impact.config import PRUNED_DIRS, ConfigError, DIConfig, match_glob
from pytest_ast_impact.di.base import (
    AnalysisContext,
    GeneratedBindings,
    resolve_dotted_to_module,
)

logger = logging.getLogger(__name__)

_DOTTED_STRING_RE = re.compile(r"^([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+)(?::[a-zA-Z_]\w*)?\Z")
_IMPORT_CALL_PATH_RE = re.compile(r"^([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*)(?::[a-zA-Z_]\w*)?\Z")
_YAML_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)(?::[A-Za-z_]\w*)?"
)
_IMPORT_CALL_NAMES: frozenset[str] = frozenset({"import_module", "import_string"})
_VALID_SCANNERS: frozenset[str] = frozenset({"string_refs", "entry_points", "config_files"})


@dataclass(frozen=True)
class DiscoveredBinding:
    """Single binding discovered by a Layer 2 sync scanner."""

    source: str
    target: str
    kind: Literal["module", "file"]
    scanner: str
    detail: str = ""


def _callee_leaf_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _keyword_str_arg(call: ast.Call, *names: str) -> str | None:
    for kw in call.keywords:
        if (
            kw.arg in names
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
        ):
            return kw.value.value
    return None


def _extract_import_call_arg(call: ast.Call) -> str | None:
    leaf = _callee_leaf_name(call.func)
    if leaf not in _IMPORT_CALL_NAMES:
        return None
    if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        return call.args[0].value
    return _keyword_str_arg(call, "name", "dotted_path")


def scan_string_refs(ctx: AnalysisContext) -> list[DiscoveredBinding]:
    """Scan Python ASTs for dynamic import calls and dotted module string literals."""
    seen: set[DiscoveredBinding] = set()
    discovered: list[DiscoveredBinding] = []

    for mod in sorted(ctx.modules_by_path.values(), key=lambda m: m.path.as_posix()):
        if not mod.module_name:
            continue

        candidates: list[tuple[str, str]] = []
        for node in ast.walk(mod.tree):
            if isinstance(node, ast.Call):
                raw_arg = _extract_import_call_arg(node)
                if raw_arg is not None:
                    match = _IMPORT_CALL_PATH_RE.match(raw_arg)
                    if match is not None:
                        candidates.append((raw_arg, match.group(1)))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                match = _DOTTED_STRING_RE.match(node.value)
                if match is not None:
                    candidates.append((node.value, match.group(1)))

        for raw_str, dotted in candidates:
            resolved_mod = resolve_dotted_to_module(dotted, ctx.known_src_modules)
            if resolved_mod is None or resolved_mod == mod.module_name:
                continue
            binding = DiscoveredBinding(
                source=resolved_mod,
                target=mod.module_name,
                kind="module",
                scanner="string_refs",
                detail=raw_str,
            )
            if binding not in seen:
                seen.add(binding)
                discovered.append(binding)

    return discovered


def _extract_entry_point_group_call(call: ast.Call) -> str | None:
    leaf = _callee_leaf_name(call.func)
    if leaf == "entry_points":
        return _keyword_str_arg(call, "group")
    if isinstance(call.func, ast.Attribute) and call.func.attr == "select":
        return _keyword_str_arg(call, "group")
    return None


def scan_entry_points(ctx: AnalysisContext) -> list[DiscoveredBinding]:
    """Scan `[project.entry-points]` in `pyproject.toml` and link to `entry_points()` loaders."""
    pyproject_path = ctx.worktree_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return []

    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
        logger.warning(
            "pytest-ast-impact-sync: skipping malformed %s during entry_points scan: %s",
            pyproject_path,
            exc,
        )
        return []

    project = data.get("project")
    if not isinstance(project, dict):
        return []
    entry_points_table = project.get("entry-points")
    if not isinstance(entry_points_table, dict):
        return []

    group_plugins: dict[str, set[str]] = defaultdict(set)
    for group, entries in entry_points_table.items():
        if not isinstance(group, str) or not isinstance(entries, dict):
            continue
        for target_spec in entries.values():
            if not isinstance(target_spec, str):
                continue
            dotted = target_spec.split(":", 1)[0].strip()
            if _IMPORT_CALL_PATH_RE.match(dotted) is None:
                continue
            resolved_mod = resolve_dotted_to_module(dotted, ctx.known_src_modules)
            if resolved_mod is not None:
                group_plugins[group].add(resolved_mod)

    if not group_plugins:
        return []

    seen: set[DiscoveredBinding] = set()
    discovered: list[DiscoveredBinding] = []

    for mod in sorted(ctx.modules_by_path.values(), key=lambda m: m.path.as_posix()):
        if not mod.module_name:
            continue
        for node in ast.walk(mod.tree):
            if not isinstance(node, ast.Call):
                continue
            group_name = _extract_entry_point_group_call(node)
            if group_name is None or group_name not in group_plugins:
                continue
            for plugin_mod in sorted(group_plugins[group_name]):
                if plugin_mod == mod.module_name:
                    continue
                binding = DiscoveredBinding(
                    source=plugin_mod,
                    target=mod.module_name,
                    kind="module",
                    scanner="entry_points",
                    detail=f"group={group_name}",
                )
                if binding not in seen:
                    seen.add(binding)
                    discovered.append(binding)

    return discovered


def _collect_nested_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            _collect_nested_strings(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_nested_strings(item, out)


def _extract_config_candidates(file_path: Path) -> list[tuple[str, str]]:
    """Extract `(raw_str, dotted_path)` candidates from a config file."""
    suffix = file_path.suffix.lower()
    raw_strings: list[str] = []

    if suffix == ".toml":
        try:
            data = tomllib.loads(file_path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
            logger.warning(
                "pytest-ast-impact-sync: skipping unreadable TOML %s: %s", file_path, exc
            )
            return []
        _collect_nested_strings(data, raw_strings)
    elif suffix == ".json":
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            logger.warning(
                "pytest-ast-impact-sync: skipping unreadable JSON %s: %s", file_path, exc
            )
            return []
        _collect_nested_strings(data, raw_strings)
    elif suffix == ".ini":
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(file_path.read_text(encoding="utf-8"))
        except (configparser.Error, UnicodeDecodeError, OSError) as exc:
            logger.warning("pytest-ast-impact-sync: skipping unreadable INI %s: %s", file_path, exc)
            return []
        raw_strings.extend(parser.defaults().values())
        for section in parser.sections():
            for _, val in parser.items(section, raw=True):
                raw_strings.append(val)
    else:
        try:
            text = file_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            logger.warning(
                "pytest-ast-impact-sync: skipping unreadable file %s: %s", file_path, exc
            )
            return []
        candidates: list[tuple[str, str]] = []
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            for match in _YAML_TOKEN_RE.finditer(line):
                candidates.append((match.group(0), match.group(1)))
        return candidates

    validated: list[tuple[str, str]] = []
    for raw in raw_strings:
        dotted_match = _DOTTED_STRING_RE.match(raw.strip())
        if dotted_match is not None:
            validated.append((raw.strip(), dotted_match.group(1)))
    return validated


def scan_config_files(
    ctx: AnalysisContext,
    config_globs: Sequence[str],
) -> list[DiscoveredBinding]:
    """Scan non-Python config files matching `config_globs` for known source module references."""
    if not config_globs or not ctx.worktree_root.is_dir():
        return []

    seen: set[DiscoveredBinding] = set()
    discovered: list[DiscoveredBinding] = []

    for dirpath, dirnames, filenames in os.walk(ctx.worktree_root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in PRUNED_DIRS and not d.endswith(".egg-info")
        )
        base = Path(dirpath)
        for filename in sorted(filenames):
            file_path = base / filename
            try:
                rel_posix = file_path.relative_to(ctx.worktree_root).as_posix()
            except ValueError:
                continue
            if not any(match_glob(rel_posix, pat) for pat in config_globs):
                continue

            for raw_str, dotted in _extract_config_candidates(file_path):
                resolved_mod = resolve_dotted_to_module(dotted, ctx.known_src_modules)
                if resolved_mod is None:
                    continue
                binding = DiscoveredBinding(
                    source=rel_posix,
                    target=resolved_mod,
                    kind="file",
                    scanner="config_files",
                    detail=raw_str,
                )
                if binding not in seen:
                    seen.add(binding)
                    discovered.append(binding)

    return discovered


def run_sync_scanners(
    ctx: AnalysisContext,
    cfg: DIConfig,
) -> tuple[GeneratedBindings, list[DiscoveredBinding]]:
    """Run all configured Layer 2 scanners and return sorted, deduplicated bindings."""
    for scanner_name in cfg.sync_scanners:
        if scanner_name not in _VALID_SCANNERS:
            available = ", ".join(sorted(_VALID_SCANNERS))
            raise ConfigError(
                f"Unknown sync scanner '{scanner_name}' in "
                f"[tool.pytest_ast_impact.di].sync_scanners. Available: {available}"
            )

    raw_discovered: set[DiscoveredBinding] = set()
    ran: set[str] = set()
    for scanner_name in cfg.sync_scanners:
        if scanner_name in ran:
            continue
        ran.add(scanner_name)
        if scanner_name == "string_refs":
            raw_discovered.update(scan_string_refs(ctx))
        elif scanner_name == "entry_points":
            raw_discovered.update(scan_entry_points(ctx))
        elif scanner_name == "config_files":
            raw_discovered.update(scan_config_files(ctx, cfg.sync_config_globs))

    sorted_discovered = sorted(
        raw_discovered,
        key=lambda b: (b.scanner, b.kind, b.source, b.target, b.detail),
    )

    mod_map: dict[str, set[str]] = defaultdict(set)
    file_map: dict[str, set[str]] = defaultdict(set)
    for binding in sorted_discovered:
        if binding.kind == "module":
            mod_map[binding.source].add(binding.target)
        else:
            file_map[binding.source].add(binding.target)

    bindings = GeneratedBindings(
        module_bindings={k: tuple(sorted(v)) for k, v in sorted(mod_map.items())},
        file_deps={k: tuple(sorted(v)) for k, v in sorted(file_map.items())},
    )
    return bindings, sorted_discovered
