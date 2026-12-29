from __future__ import annotations

from pathlib import Path

import pytest

from pytest_ast_impact.config import (
    ConfigError,
    ImpactPlan,
    PluginConfig,
    find_fallback_reason,
    load_config,
    match_glob,
    resolve_extra_deps,
)


def test_load_config_defaults_when_pyproject_missing(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    assert cfg == PluginConfig()
    assert cfg.base_ref == "origin/main"
    assert cfg.src_roots == ("src",)
    assert cfg.test_roots == ("tests",)
    assert cfg.empty_exit_zero is True
    assert "conftest.py" in cfg.global_invalidators
    assert "pyproject.toml" in cfg.global_invalidators
    assert "poetry.lock" in cfg.global_invalidators
    assert "uv.lock" in cfg.global_invalidators
    assert cfg.fallback_globs == ()
    assert cfg.extra_deps == {}


def test_load_config_parses_tool_section(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.pytest_ast_impact]
base_ref = "origin/develop"
src_roots = ["src", "packages/shared"]
test_roots = ["tests", "integration_tests"]
empty_exit_zero = false
global_invalidators = ["pyproject.toml", "conftest.py"]
fallback_globs = ["migrations/**", "src/**/settings.py"]

[tool.pytest_ast_impact.extra_deps]
"src/app/web/templates/**" = ["tests/web/**"]
"config/routes.yaml" = ["tests/web/test_routes.py", "tests/cli/**"]
""".strip(),
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)
    assert cfg.base_ref == "origin/develop"
    assert cfg.src_roots == ("src", "packages/shared")
    assert cfg.test_roots == ("tests", "integration_tests")
    assert cfg.empty_exit_zero is False
    assert cfg.global_invalidators == ("pyproject.toml", "conftest.py")
    assert cfg.fallback_globs == ("migrations/**", "src/**/settings.py")
    assert cfg.extra_deps == {
        "src/app/web/templates/**": ("tests/web/**",),
        "config/routes.yaml": ("tests/web/test_routes.py", "tests/cli/**"),
    }


def test_load_config_raises_on_malformed_toml(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.pytest_ast_impact\nbroken", encoding="utf-8")
    with pytest.raises(ConfigError, match="pyproject.toml"):
        load_config(tmp_path)


def test_load_config_raises_on_invalid_field_type(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.pytest_ast_impact]
src_roots = "src"
""".strip(),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="src_roots"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("migrations/001.sql", "migrations/**", True),
        ("migrations/v2/002.py", "migrations/**", True),
        ("other/migrations/001.sql", "migrations/**", False),
        ("src/settings.py", "src/**/settings.py", True),
        ("src/app/settings.py", "src/**/settings.py", True),
        ("src/app/web/settings.py", "src/**/settings.py", True),
        ("src/app/settings_local.py", "src/**/settings.py", False),
        ("tests/web/test_a.py", "tests/web/*.py", True),
        ("tests/web/sub/test_a.py", "tests/web/*.py", False),
        ("tests/web/sub/test_a.py", "tests/web/**/*.py", True),
        ("a/b.py", "a/?.py", True),
        ("a/bc.py", "a/?.py", False),
    ],
)
def test_match_glob(path: str, pattern: str, expected: bool) -> None:
    assert match_glob(path, pattern) is expected


def test_find_fallback_reason_matches_basename_global_invalidator(tmp_path: Path) -> None:
    cfg = PluginConfig()
    changed = frozenset({(tmp_path / "tests" / "web" / "conftest.py").resolve()})
    reason = find_fallback_reason(changed, tmp_path.resolve(), cfg)
    assert reason is not None
    assert "conftest.py" in reason


def test_find_fallback_reason_matches_fallback_globs(tmp_path: Path) -> None:
    cfg = PluginConfig(fallback_globs=("migrations/**", "src/**/settings.py"))
    changed = frozenset({(tmp_path / "src" / "app" / "settings.py").resolve()})
    reason = find_fallback_reason(changed, tmp_path.resolve(), cfg)
    assert reason is not None
    assert "src/**/settings.py" in reason
    assert "src/app/settings.py" in reason


def test_find_fallback_reason_returns_none_for_regular_module(tmp_path: Path) -> None:
    cfg = PluginConfig(fallback_globs=("migrations/**",))
    changed = frozenset({(tmp_path / "src" / "app" / "core" / "auth.py").resolve()})
    assert find_fallback_reason(changed, tmp_path.resolve(), cfg) is None


def test_resolve_extra_deps_selects_matching_python_test_files(tmp_path: Path) -> None:
    (tmp_path / "tests" / "web").mkdir(parents=True)
    (tmp_path / "tests" / "cli").mkdir(parents=True)
    web_test = (tmp_path / "tests" / "web" / "test_views.py").resolve()
    web_txt = (tmp_path / "tests" / "web" / "fixture.html").resolve()
    cli_test = (tmp_path / "tests" / "cli" / "test_cli.py").resolve()
    web_test.write_text("def test_v(): pass\n", encoding="utf-8")
    web_txt.write_text("<h1>hi</h1>\n", encoding="utf-8")
    cli_test.write_text("def test_c(): pass\n", encoding="utf-8")

    cfg = PluginConfig(extra_deps={"src/app/web/templates/**": ("tests/web/**",)})
    changed = frozenset({(tmp_path / "src" / "app" / "web" / "templates" / "index.html").resolve()})

    selected = resolve_extra_deps(changed, tmp_path.resolve(), cfg)
    assert selected == {web_test}


def test_impact_plan_is_frozen_dataclass() -> None:
    plan = ImpactPlan(mode="disabled", base_ref="origin/main")
    assert plan.mode == "disabled"
    assert plan.changed_files == frozenset()
    assert plan.selected_test_files is None
    assert plan.fallback_reason is None
    assert plan.analysis_ms == 0
