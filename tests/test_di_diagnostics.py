from __future__ import annotations

from pathlib import Path

from pytest_ast_impact.config import DIConfig
from pytest_ast_impact.di.base import GeneratedBindings
from pytest_ast_impact.di.diagnostics import (
    find_unmatched_sync_configs,
    format_unmatched_sync_config_notes,
)


def test_find_unmatched_sync_configs_reports_unreferenced_config(tmp_path: Path) -> None:
    cfg_file = (tmp_path / "config" / "app.yaml").resolve()
    di_cfg = DIConfig()

    unmatched_none = find_unmatched_sync_configs(
        changed_files=frozenset({cfg_file}),
        worktree_root=tmp_path,
        di_cfg=di_cfg,
        generated_bindings=None,
        extra_deps={},
    )
    assert unmatched_none == ("config/app.yaml",)

    unmatched_empty = find_unmatched_sync_configs(
        changed_files=frozenset({cfg_file}),
        worktree_root=tmp_path,
        di_cfg=di_cfg,
        generated_bindings=GeneratedBindings(),
        extra_deps={},
    )
    assert unmatched_empty == ("config/app.yaml",)


def test_find_unmatched_sync_configs_skips_file_deps_match(tmp_path: Path) -> None:
    exact_file = (tmp_path / "config" / "app.yaml").resolve()
    glob_file = (tmp_path / "config" / "nested" / "services.toml").resolve()
    bindings = GeneratedBindings(
        file_deps={
            "config/app.yaml": ("pkg.app",),
            "config/**/*.toml": ("pkg.services",),
        }
    )

    unmatched = find_unmatched_sync_configs(
        changed_files=frozenset({exact_file, glob_file}),
        worktree_root=tmp_path,
        di_cfg=DIConfig(),
        generated_bindings=bindings,
        extra_deps={},
    )
    assert unmatched == ()


def test_find_unmatched_sync_configs_skips_extra_deps_match(tmp_path: Path) -> None:
    exact_file = (tmp_path / "config" / "app.yaml").resolve()
    glob_file = (tmp_path / "config" / "env" / "prod.json").resolve()

    unmatched = find_unmatched_sync_configs(
        changed_files=frozenset({exact_file, glob_file}),
        worktree_root=tmp_path,
        di_cfg=DIConfig(),
        generated_bindings=None,
        extra_deps={
            "config/app.yaml": ("tests/test_app.py",),
            "config/**/*.json": ("tests/test_config.py",),
        },
    )
    assert unmatched == ()


def test_find_unmatched_sync_configs_skips_non_matching_files(tmp_path: Path) -> None:
    py_file = (tmp_path / "src" / "pkg" / "core.py").resolve()
    md_file = (tmp_path / "README.md").resolve()

    unmatched = find_unmatched_sync_configs(
        changed_files=frozenset({py_file, md_file}),
        worktree_root=tmp_path,
        di_cfg=DIConfig(),
        generated_bindings=None,
        extra_deps={},
    )
    assert unmatched == ()


def test_find_unmatched_sync_configs_returns_empty_when_di_disabled(tmp_path: Path) -> None:
    cfg_file = (tmp_path / "config" / "app.yaml").resolve()

    unmatched = find_unmatched_sync_configs(
        changed_files=frozenset({cfg_file}),
        worktree_root=tmp_path,
        di_cfg=DIConfig(enabled=False),
        generated_bindings=None,
        extra_deps={},
    )
    assert unmatched == ()


def test_find_unmatched_sync_configs_handles_empty_globs_and_empty_changes(tmp_path: Path) -> None:
    cfg_file = (tmp_path / "config" / "app.yaml").resolve()

    assert (
        find_unmatched_sync_configs(
            changed_files=frozenset({cfg_file}),
            worktree_root=tmp_path,
            di_cfg=DIConfig(sync_config_globs=()),
            generated_bindings=None,
            extra_deps={},
        )
        == ()
    )
    assert (
        find_unmatched_sync_configs(
            changed_files=frozenset(),
            worktree_root=tmp_path,
            di_cfg=DIConfig(),
            generated_bindings=None,
            extra_deps={},
        )
        == ()
    )


def test_find_unmatched_sync_configs_returns_sorted_deduplicated_paths(tmp_path: Path) -> None:
    z_file = (tmp_path / "config" / "z.yaml").resolve()
    a_file = (tmp_path / "config" / "a.toml").resolve()
    dup_a_file = tmp_path / "config" / "a.toml"
    matched_file = (tmp_path / "config" / "m.yml").resolve()

    unmatched = find_unmatched_sync_configs(
        changed_files=frozenset({z_file, a_file, dup_a_file, matched_file}),
        worktree_root=tmp_path,
        di_cfg=DIConfig(),
        generated_bindings=GeneratedBindings(file_deps={"config/m.yml": ("pkg.mod",)}),
        extra_deps={},
    )
    assert unmatched == ("config/a.toml", "config/z.yaml")


def test_format_unmatched_sync_config_notes() -> None:
    assert format_unmatched_sync_config_notes(()) == []
    notes = format_unmatched_sync_config_notes(("config/a.toml", "config/app.yaml"))
    assert notes == [
        "sync_config_globs matched config/a.toml but 0 DI bindings referenced it — "
        "consider extra_deps if static tests should run",
        "sync_config_globs matched config/app.yaml but 0 DI bindings referenced it — "
        "consider extra_deps if static tests should run",
    ]
