from __future__ import annotations

from pathlib import Path

import pytest

from pytest_ast_impact.config import (
    DEFAULT_BINDINGS_FILE,
    DEFAULT_IGNORED_BASES,
    DEFAULT_SYNC_CONFIG_GLOBS,
    DEFAULT_SYNC_SCANNERS,
    DEFAULT_TEST_FILE_GLOBS,
    BoundariesConfig,
    ConfigError,
    DIConfig,
    DIReportSummary,
    HubStat,
    ImpactPlan,
    PluginConfig,
    SubtypePropagation,
    TraceStep,
    find_fallback_reason,
    is_test_file,
    load_config,
    load_generated_bindings,
    match_glob,
    resolve_extra_deps,
)
from pytest_ast_impact.di.base import GeneratedBindings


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
    assert plan.di is None


def test_di_config_defaults_and_effective_ignored_bases() -> None:
    di = DIConfig()
    assert di.enabled is True
    assert di.adapters == ("auto",)
    assert di.ignored_bases == DEFAULT_IGNORED_BASES
    assert di.extra_ignored_bases == ()
    assert di.container_modules == ()
    assert di.max_fanout_warn == 50
    assert di.bindings_file == DEFAULT_BINDINGS_FILE
    assert di.sync_config_globs == DEFAULT_SYNC_CONFIG_GLOBS
    assert di.sync_scanners == DEFAULT_SYNC_SCANNERS
    assert di.effective_ignored_bases == frozenset(DEFAULT_IGNORED_BASES)

    custom = DIConfig(extra_ignored_bases=("app.core.BaseEntity", "object"))
    assert "app.core.BaseEntity" in custom.effective_ignored_bases
    assert "pydantic.BaseModel" in custom.effective_ignored_bases


def test_di_report_summary_and_impact_plan_di() -> None:
    summary = DIReportSummary(
        enabled=True,
        adapters=("subtype", "fastapi"),
        bindings_file_loaded=False,
        edges_indexed=10,
        edges_traversed=2,
    )
    assert summary.traversed_edges == ()
    plan = ImpactPlan(mode="filtered", base_ref="origin/main", di=summary)
    assert plan.di == summary


def test_load_config_parses_di_section(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.pytest_ast_impact.di]
enabled = false
adapters = ["subtype", "fastapi"]
ignored_bases = ["object", "abc.ABC"]
extra_ignored_bases = ["app.core.BaseEntity"]
container_modules = ["src/app/container.py"]
max_fanout_warn = 0
bindings_file = ""
sync_config_globs = ["etc/**/*.toml"]
sync_scanners = ["string_refs"]
""".strip(),
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)
    assert cfg.di.enabled is False
    assert cfg.di.adapters == ("subtype", "fastapi")
    assert cfg.di.ignored_bases == ("object", "abc.ABC")
    assert cfg.di.extra_ignored_bases == ("app.core.BaseEntity",)
    assert cfg.di.effective_ignored_bases == frozenset({"object", "abc.ABC", "app.core.BaseEntity"})
    assert cfg.di.container_modules == ("src/app/container.py",)
    assert cfg.di.max_fanout_warn == 0
    assert cfg.di.bindings_file == ""
    assert cfg.di.sync_config_globs == ("etc/**/*.toml",)
    assert cfg.di.sync_scanners == ("string_refs",)


@pytest.mark.parametrize(
    ("toml_body", "match"),
    [
        ("[tool.pytest_ast_impact]\ndi = 'bad'\n", "di"),
        ("[tool.pytest_ast_impact.di]\nenabled = 'yes'\n", "enabled"),
        ("[tool.pytest_ast_impact.di]\nadapters = 'auto'\n", "adapters"),
        ("[tool.pytest_ast_impact.di]\nignored_bases = [123]\n", "ignored_bases"),
        ("[tool.pytest_ast_impact.di]\nextra_ignored_bases = 'Base'\n", "extra_ignored_bases"),
        ("[tool.pytest_ast_impact.di]\ncontainer_modules = 1\n", "container_modules"),
        ("[tool.pytest_ast_impact.di]\nmax_fanout_warn = -1\n", "max_fanout_warn"),
        ("[tool.pytest_ast_impact.di]\nmax_fanout_warn = true\n", "max_fanout_warn"),
        ("[tool.pytest_ast_impact.di]\nbindings_file = 123\n", "bindings_file"),
        ("[tool.pytest_ast_impact.di]\nsync_config_globs = 'config/**'\n", "sync_config_globs"),
        ("[tool.pytest_ast_impact.di]\nsync_scanners = 'string_refs'\n", "sync_scanners"),
    ],
)
def test_load_config_di_validation_errors(tmp_path: Path, toml_body: str, match: str) -> None:
    (tmp_path / "pyproject.toml").write_text(toml_body, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_load_generated_bindings_returns_empty_when_missing_or_disabled(tmp_path: Path) -> None:
    assert load_generated_bindings(tmp_path, DIConfig()) == (GeneratedBindings(), False)

    (tmp_path / DEFAULT_BINDINGS_FILE).write_text(
        """
schema_version = 1

[module_bindings]
"app.repos.pg" = ["app.core.ports"]
""".strip(),
        encoding="utf-8",
    )

    # Master kill-switch disables Layer 2 even when bindings file exists
    assert load_generated_bindings(tmp_path, DIConfig(enabled=False)) == (
        GeneratedBindings(),
        False,
    )

    # Empty bindings_file disables Layer 2
    assert load_generated_bindings(tmp_path, DIConfig(bindings_file="   ")) == (
        GeneratedBindings(),
        False,
    )


def test_load_generated_bindings_parses_valid_v1_file(tmp_path: Path) -> None:
    (tmp_path / DEFAULT_BINDINGS_FILE).write_text(
        """
schema_version = 1

[module_bindings]
"app.repos.pg" = ["app.core.container", "app.core.ports"]

[file_deps]
"config/services.yaml" = ["app.repos.pg"]
""".strip(),
        encoding="utf-8",
    )

    bindings, loaded = load_generated_bindings(tmp_path, DIConfig())
    assert loaded is True
    assert bindings == GeneratedBindings(
        module_bindings={"app.repos.pg": ("app.core.container", "app.core.ports")},
        file_deps={"config/services.yaml": ("app.repos.pg",)},
    )


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("schema_version = [broken\n", "parse"),
        ("[module_bindings]\n'a' = ['b']\n", "schema_version"),
        ("schema_version = 2\n", "schema_version"),
        ("schema_version = true\n", "schema_version"),
        ("schema_version = 1\nmodule_bindings = 'bad'\n", "module_bindings"),
        ("schema_version = 1\n[module_bindings]\n'a' = 'b'\n", "module_bindings"),
        ("schema_version = 1\nfile_deps = []\n", "file_deps"),
        ("schema_version = 1\n[file_deps]\n'config/a.yaml' = [123]\n", "file_deps"),
    ],
)
def test_load_generated_bindings_raises_config_error_on_invalid_file(
    tmp_path: Path,
    content: str,
    match: str,
) -> None:
    (tmp_path / DEFAULT_BINDINGS_FILE).write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_generated_bindings(tmp_path, DIConfig())


def test_load_config_v03_defaults(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    assert DEFAULT_TEST_FILE_GLOBS == ("test_*.py", "*_test.py")
    assert cfg.strict_init_ancestors is False
    assert cfg.test_file_globs == DEFAULT_TEST_FILE_GLOBS


def test_load_config_parses_v03_fields(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.pytest_ast_impact]
strict_init_ancestors = true
test_file_globs = ["test_*.py", "tests/specs/**/*.py"]
""".strip(),
        encoding="utf-8",
    )
    cfg = load_config(tmp_path)
    assert cfg.strict_init_ancestors is True
    assert cfg.test_file_globs == ("test_*.py", "tests/specs/**/*.py")


@pytest.mark.parametrize(
    ("toml_body", "match"),
    [
        ("[tool.pytest_ast_impact]\nstrict_init_ancestors = 'true'\n", "strict_init_ancestors"),
        ("[tool.pytest_ast_impact]\nstrict_init_ancestors = 1\n", "strict_init_ancestors"),
        ("[tool.pytest_ast_impact]\ntest_file_globs = 'test_*.py'\n", "test_file_globs"),
        ("[tool.pytest_ast_impact]\ntest_file_globs = [123]\n", "test_file_globs"),
    ],
)
def test_load_config_v03_validation_errors(tmp_path: Path, toml_body: str, match: str) -> None:
    (tmp_path / "pyproject.toml").write_text(toml_body, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ("rel_path", "globs", "expected"),
    [
        ("tests/test_auth.py", DEFAULT_TEST_FILE_GLOBS, True),
        ("tests/unit/auth_test.py", DEFAULT_TEST_FILE_GLOBS, True),
        ("tests/helpers.py", DEFAULT_TEST_FILE_GLOBS, False),
        ("tests/fakes/fake_db.py", DEFAULT_TEST_FILE_GLOBS, False),
        ("tests/conftest.py", DEFAULT_TEST_FILE_GLOBS, False),
        ("tests/__init__.py", DEFAULT_TEST_FILE_GLOBS, False),
        ("tests/test_notes.txt", DEFAULT_TEST_FILE_GLOBS, False),
        ("tests/specs/check_api.py", ("tests/specs/**/*.py",), True),
        ("tests/unit/check_api.py", ("tests/specs/**/*.py",), False),
        ("tests/specs/conftest.py", ("tests/specs/**/*.py",), False),
        ("tests/specs/__init__.py", ("tests/specs/**/*.py",), False),
    ],
)
def test_is_test_file(
    tmp_path: Path,
    rel_path: str,
    globs: tuple[str, ...],
    expected: bool,
) -> None:
    candidate = tmp_path / rel_path
    assert is_test_file(candidate, tmp_path, globs) is expected


def test_impact_plan_unmatched_sync_configs() -> None:
    default_plan = ImpactPlan(mode="filtered", base_ref="origin/main")
    assert default_plan.unmatched_sync_configs == ()

    plan = ImpactPlan(
        mode="filtered",
        base_ref="origin/main",
        unmatched_sync_configs=("config/app.yaml", "config/extra.toml"),
    )
    assert plan.unmatched_sync_configs == ("config/app.yaml", "config/extra.toml")


def test_resolve_extra_deps_filters_helpers_in_dir_and_glob_but_honors_explicit_file(
    tmp_path: Path,
) -> None:
    (tmp_path / "tests" / "web" / "fakes").mkdir(parents=True)
    web_test = (tmp_path / "tests" / "web" / "test_views.py").resolve()
    web_suffix_test = (tmp_path / "tests" / "web" / "views_test.py").resolve()
    web_helper = (tmp_path / "tests" / "web" / "helpers.py").resolve()
    web_fake = (tmp_path / "tests" / "web" / "fakes" / "fake_db.py").resolve()
    web_conftest = (tmp_path / "tests" / "web" / "conftest.py").resolve()
    web_init = (tmp_path / "tests" / "web" / "__init__.py").resolve()
    explicit_file = (tmp_path / "tests" / "web" / "custom_checks.py").resolve()

    for path in (
        web_test,
        web_suffix_test,
        web_helper,
        web_fake,
        web_conftest,
        web_init,
        explicit_file,
    ):
        path.write_text("# test fixture\n", encoding="utf-8")

    changed = frozenset({(tmp_path / "config" / "routes.yaml").resolve()})

    # Glob expansion skips non-test helper files
    glob_cfg = PluginConfig(extra_deps={"config/routes.yaml": ("tests/web/**",)})
    assert resolve_extra_deps(changed, tmp_path.resolve(), glob_cfg) == {
        web_test,
        web_suffix_test,
    }

    # Directory expansion skips non-test helper files
    dir_cfg = PluginConfig(extra_deps={"config/routes.yaml": ("tests/web",)})
    assert resolve_extra_deps(changed, tmp_path.resolve(), dir_cfg) == {
        web_test,
        web_suffix_test,
    }

    # Explicit single-file target path is still honored
    explicit_cfg = PluginConfig(
        extra_deps={"config/routes.yaml": ("tests/web/custom_checks.py",)},
    )
    assert resolve_extra_deps(changed, tmp_path.resolve(), explicit_cfg) == {explicit_file}


def test_load_config_v04_defaults(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    assert cfg.symbol_level_diff is True
    assert cfg.boundaries == BoundariesConfig()
    assert cfg.boundaries.stop_traversal_globs == ()
    assert cfg.boundaries.ignore_lazy_imports_in == ()
    assert cfg.di.subtype_propagation == "direct"
    assert cfg.di.prune_sibling_subtypes is True


@pytest.mark.parametrize("mode", ["direct", "transitive", "off"])
def test_load_config_parses_v04_subtype_propagation_modes(
    tmp_path: Path,
    mode: SubtypePropagation,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        f"""
[tool.pytest_ast_impact.di]
subtype_propagation = "{mode}"
""".strip(),
        encoding="utf-8",
    )
    cfg = load_config(tmp_path)
    assert cfg.di.subtype_propagation == mode


def test_load_config_parses_v04_fields(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.pytest_ast_impact]
symbol_level_diff = false

[tool.pytest_ast_impact.di]
subtype_propagation = "transitive"
prune_sibling_subtypes = false

[tool.pytest_ast_impact.boundaries]
stop_traversal_globs = ["src/pkg/cli/serve.py", "src/pkg/dispatch/**"]
ignore_lazy_imports_in = ["src/pkg/cli/*.py"]
""".strip(),
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)
    assert cfg.symbol_level_diff is False
    assert cfg.di.subtype_propagation == "transitive"
    assert cfg.di.prune_sibling_subtypes is False
    assert cfg.boundaries == BoundariesConfig(
        stop_traversal_globs=("src/pkg/cli/serve.py", "src/pkg/dispatch/**"),
        ignore_lazy_imports_in=("src/pkg/cli/*.py",),
    )


@pytest.mark.parametrize(
    ("toml_body", "match"),
    [
        ("[tool.pytest_ast_impact]\nsymbol_level_diff = 'false'\n", "symbol_level_diff"),
        ("[tool.pytest_ast_impact]\nsymbol_level_diff = 0\n", "symbol_level_diff"),
        ("[tool.pytest_ast_impact.di]\nsubtype_propagation = 'always'\n", "subtype_propagation"),
        ("[tool.pytest_ast_impact.di]\nsubtype_propagation = true\n", "subtype_propagation"),
        ("[tool.pytest_ast_impact.di]\nprune_sibling_subtypes = 'no'\n", "prune_sibling_subtypes"),
        ("[tool.pytest_ast_impact.di]\nprune_sibling_subtypes = 1\n", "prune_sibling_subtypes"),
        ("[tool.pytest_ast_impact]\nboundaries = 'bad'\n", "boundaries"),
        ("[tool.pytest_ast_impact]\nboundaries = []\n", "boundaries"),
        (
            "[tool.pytest_ast_impact.boundaries]\nstop_traversal_globs = 'src/a.py'\n",
            "stop_traversal_globs",
        ),
        (
            "[tool.pytest_ast_impact.boundaries]\nstop_traversal_globs = [123]\n",
            "stop_traversal_globs",
        ),
        (
            "[tool.pytest_ast_impact.boundaries]\nignore_lazy_imports_in = 'src/a.py'\n",
            "ignore_lazy_imports_in",
        ),
        (
            "[tool.pytest_ast_impact.boundaries]\nignore_lazy_imports_in = [true]\n",
            "ignore_lazy_imports_in",
        ),
    ],
)
def test_load_config_v04_validation_errors(tmp_path: Path, toml_body: str, match: str) -> None:
    (tmp_path / "pyproject.toml").write_text(toml_body, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_provenance_hub_and_impact_plan_v04_models() -> None:
    step = TraceStep(
        source="pkg.dashboard.deps",
        target="pkg.composition.container",
        edge_kind="import",
        detail="build_fastapi_app",
    )
    step_default = TraceStep(
        source="pkg.composition.container",
        target="tests/test_web.py",
        edge_kind="import",
    )
    assert step_default.detail == ""

    hub = HubStat(node="pkg.composition.container", count=12, edge_kind="import")
    hub_default = HubStat(node="pkg.cli.serve", count=5)
    assert hub_default.edge_kind == ""

    default_plan = ImpactPlan(mode="filtered", base_ref="origin/main")
    assert default_plan.traces == {}
    assert default_plan.top_hubs == ()

    plan = ImpactPlan(
        mode="filtered",
        base_ref="origin/main",
        traces={"tests/test_web.py": (step, step_default)},
        top_hubs=(hub, hub_default),
    )
    assert plan.traces == {"tests/test_web.py": (step, step_default)}
    assert plan.top_hubs == (hub, hub_default)
