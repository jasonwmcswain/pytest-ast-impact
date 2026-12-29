"""Unit tests for Layer 2 automated binding sync scanners and CLI."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from pytest_ast_impact.config import ConfigError, DIConfig, load_generated_bindings
from pytest_ast_impact.di.base import GeneratedBindings
from pytest_ast_impact.di.scanners import (
    DiscoveredBinding,
    run_sync_scanners,
    scan_config_files,
    scan_entry_points,
    scan_string_refs,
)
from pytest_ast_impact.di.sync import main, serialize_bindings_toml, sync_bindings
from pytest_ast_impact.graph import build_analysis_context


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _make_sample_repo(tmp_path: Path) -> Path:
    _write(tmp_path / "src/pkg/__init__.py", "")
    _write(tmp_path / "src/pkg/plugins/__init__.py", "")
    _write(
        tmp_path / "src/pkg/plugins/alpha.py",
        "class AlphaHandler:\n    pass\n",
    )
    _write(
        tmp_path / "src/pkg/plugins/beta.py",
        "class BetaHandler:\n    pass\n",
    )
    _write(
        tmp_path / "src/pkg/plugins/billing.py",
        "def register():\n    return 'billing'\n",
    )
    _write(
        tmp_path / "src/pkg/core/__init__.py",
        "",
    )
    _write(
        tmp_path / "src/pkg/core/loader.py",
        (
            "import importlib\n"
            "import importlib.metadata\n"
            "\n"
            "BACKEND_SPEC = 'pkg.plugins.beta:BetaHandler'\n"
            "URL = 'https://example.com/pkg.plugins.alpha'\n"
            "VERSION = '1.2.3'\n"
            "TEXT = 'not a module path pkg.plugins.alpha'\n"
            "THIRD_PARTY = 'requests.adapters.HTTPAdapter'\n"
            "\n"
            "def load_alpha():\n"
            "    return importlib.import_module('pkg.plugins.alpha')\n"
            "\n"
            "def load_plugins():\n"
            "    return list(importlib.metadata.entry_points(group='pkg.plugins'))\n"
        ),
    )
    _write(
        tmp_path / "src/pkg/core/select_loader.py",
        (
            "from importlib.metadata import entry_points\n"
            "\n"
            "def discover():\n"
            "    return entry_points().select(group='pkg.plugins')\n"
        ),
    )
    _write(
        tmp_path / "tests/test_loader.py",
        "from pkg.core import loader\n\ndef test_ok():\n    assert loader is not None\n",
    )
    _write(
        tmp_path / "pyproject.toml",
        (
            "[project]\n"
            'name = "sample"\n'
            'version = "0.1.0"\n'
            "\n"
            '[project.entry-points."pkg.plugins"]\n'
            'billing = "pkg.plugins.billing:register"\n'
            'external = "other_pkg.ext:plugin"\n'
        ),
    )
    return tmp_path


class TestStringRefsScanner:
    def test_discovers_import_module_import_string_and_dotted_literals(
        self, tmp_path: Path
    ) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(
            repo / "src/pkg/core/dynamic.py",
            (
                "def load(import_string):\n"
                "    return import_string('pkg.plugins.beta:BetaHandler')\n"
            ),
        )
        ctx = build_analysis_context(repo, [repo / "src"], [repo / "tests"])
        discovered = scan_string_refs(ctx)

        pairs = {(b.source, b.target, b.kind, b.scanner) for b in discovered}
        assert ("pkg.plugins.alpha", "pkg.core.loader", "module", "string_refs") in pairs
        assert ("pkg.plugins.beta", "pkg.core.loader", "module", "string_refs") in pairs
        assert ("pkg.plugins.beta", "pkg.core.dynamic", "module", "string_refs") in pairs

    def test_rejects_urls_versions_third_party_and_self_refs(self, tmp_path: Path) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(
            repo / "src/pkg/plugins/alpha.py",
            (
                "SELF_REF = 'pkg.plugins.alpha'\n"
                "URL = 'https://example.com/a.b'\n"
                "VER = '1.2.3'\n"
                "OTHER = 'unknown.pkg.mod'\n"
            ),
        )
        ctx = build_analysis_context(repo, [repo / "src"], [repo / "tests"])
        discovered = scan_string_refs(ctx)

        for binding in discovered:
            assert binding.source != binding.target
            assert binding.source in ctx.known_src_modules
            assert "https://" not in binding.detail
            assert binding.detail != "1.2.3"
            assert binding.detail != "requests.adapters.HTTPAdapter"


class TestEntryPointsScanner:
    def test_discovers_entry_points_and_select_loaders(self, tmp_path: Path) -> None:
        repo = _make_sample_repo(tmp_path)
        ctx = build_analysis_context(repo, [repo / "src"], [repo / "tests"])
        discovered = scan_entry_points(ctx)

        assert (
            DiscoveredBinding(
                source="pkg.plugins.billing",
                target="pkg.core.loader",
                kind="module",
                scanner="entry_points",
                detail="group=pkg.plugins",
            )
            in discovered
        )
        assert (
            DiscoveredBinding(
                source="pkg.plugins.billing",
                target="pkg.core.select_loader",
                kind="module",
                scanner="entry_points",
                detail="group=pkg.plugins",
            )
            in discovered
        )
        # External entry points outside known_src_modules must be ignored.
        assert all(b.source in ctx.known_src_modules for b in discovered)

    def test_malformed_pyproject_logs_warning_and_returns_empty(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(repo / "pyproject.toml", "[project\nbroken = true\n")
        ctx = build_analysis_context(repo, [repo / "src"], [repo / "tests"])

        with caplog.at_level(logging.WARNING):
            discovered = scan_entry_points(ctx)

        assert discovered == []
        assert any("pyproject.toml" in rec.message for rec in caplog.records)


class TestConfigFilesScanner:
    def test_scans_toml_json_ini_and_yaml_config_files(self, tmp_path: Path) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(
            repo / "config/services.yaml",
            (
                "# Comment mentioning pkg.plugins.billing should be ignored\n"
                "services:\n"
                "  alpha: pkg.plugins.alpha:AlphaHandler\n"
                "  url: https://example.com/pkg.plugins.beta\n"
                "  version: 1.2.3\n"
            ),
        )
        _write(
            repo / "config/app.json",
            (
                "{\n"
                '  "handler": "pkg.plugins.beta.BetaHandler",\n'
                '  "url": "https://example.com/a.b",\n'
                '  "version": "2.0.1",\n'
                '  "external": "other.lib.Thing"\n'
                "}\n"
            ),
        )
        _write(
            repo / "config/routes.toml",
            'billing = "pkg.plugins.billing:register"\nversion = "1.0.0"\n',
        )
        _write(
            repo / "config/legacy.ini",
            "[handlers]\nalpha = pkg.plugins.alpha\nurl = https://example.com/a.b\n",
        )
        # Pruned dir should never be scanned even if glob would match
        _write(
            repo / ".venv/config/ignored.yaml",
            "handler: pkg.plugins.alpha\n",
        )

        ctx = build_analysis_context(repo, [repo / "src"], [repo / "tests"])
        globs = (
            "config/**/*.toml",
            "config/**/*.json",
            "config/**/*.yaml",
            "config/**/*.yml",
            "config/**/*.ini",
        )
        discovered = scan_config_files(ctx, globs)
        pairs = {(b.source, b.target, b.kind, b.scanner) for b in discovered}

        assert ("config/services.yaml", "pkg.plugins.alpha", "file", "config_files") in pairs
        assert ("config/services.yaml", "pkg.plugins.billing", "file", "config_files") not in pairs
        assert ("config/services.yaml", "pkg.plugins.beta", "file", "config_files") not in pairs
        assert ("config/app.json", "pkg.plugins.beta", "file", "config_files") in pairs
        assert ("config/routes.toml", "pkg.plugins.billing", "file", "config_files") in pairs
        assert ("config/legacy.ini", "pkg.plugins.alpha", "file", "config_files") in pairs
        assert all(not b.source.startswith(".venv") for b in discovered)

    def test_malformed_config_files_log_warning_without_crashing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(repo / "config/bad.json", "{not valid json")
        _write(repo / "config/bad.toml", "[broken\nkey = ")
        _write(repo / "config/bad.ini", "not_a_section = value\n")
        bad_utf8 = repo / "config/bad.yaml"
        bad_utf8.parent.mkdir(parents=True, exist_ok=True)
        bad_utf8.write_bytes(b"\xff\xfe\x00invalid utf8")
        _write(repo / "config/good.json", '{"target": "pkg.plugins.alpha"}')

        ctx = build_analysis_context(repo, [repo / "src"], [repo / "tests"])
        globs = ("config/**/*.json", "config/**/*.toml", "config/**/*.ini", "config/**/*.yaml")

        with caplog.at_level(logging.WARNING):
            discovered = scan_config_files(ctx, globs)

        assert {(b.source, b.target) for b in discovered} == {
            ("config/good.json", "pkg.plugins.alpha")
        }
        assert len(caplog.records) >= 4


class TestRunSyncScanners:
    def test_aggregates_sorted_deduplicated_bindings(self, tmp_path: Path) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(repo / "config/services.yaml", "a: pkg.plugins.alpha\nb: pkg.plugins.alpha\n")
        ctx = build_analysis_context(repo, [repo / "src"], [repo / "tests"])
        bindings, discovered = run_sync_scanners(ctx, DIConfig())

        assert bindings.module_bindings["pkg.plugins.alpha"] == ("pkg.core.loader",)
        assert bindings.module_bindings["pkg.plugins.beta"] == ("pkg.core.loader",)
        assert bindings.module_bindings["pkg.plugins.billing"] == (
            "pkg.core.loader",
            "pkg.core.select_loader",
        )
        assert bindings.file_deps == {"config/services.yaml": ("pkg.plugins.alpha",)}
        assert len(discovered) > 0

    def test_unknown_scanner_raises_config_error(self, tmp_path: Path) -> None:
        repo = _make_sample_repo(tmp_path)
        ctx = build_analysis_context(repo, [repo / "src"], [repo / "tests"])
        with pytest.raises(ConfigError, match="nonexistent_scanner"):
            run_sync_scanners(ctx, DIConfig(sync_scanners=("string_refs", "nonexistent_scanner")))


class TestTomlSerializationAndCLI:
    def test_serialize_is_deterministic_and_round_trips(self, tmp_path: Path) -> None:
        bindings = GeneratedBindings(
            module_bindings={
                "pkg.z": ("pkg.b", "pkg.a", "pkg.b"),
                "pkg.a": ("pkg.c",),
            },
            file_deps={
                "config/z.yaml": ("pkg.z",),
                "config/a.yaml": ("pkg.b", "pkg.a"),
            },
        )
        text1 = serialize_bindings_toml(bindings)
        text2 = serialize_bindings_toml(bindings)
        assert text1 == text2
        assert "schema_version = 1" in text1
        assert text1.index('"pkg.a"') < text1.index('"pkg.z"')

        bindings_path = tmp_path / ".ast-impact-bindings.toml"
        bindings_path.write_text(text1, encoding="utf-8")

        loaded, was_loaded = load_generated_bindings(tmp_path, DIConfig())
        assert was_loaded is True
        assert loaded == GeneratedBindings(
            module_bindings={
                "pkg.a": ("pkg.c",),
                "pkg.z": ("pkg.a", "pkg.b"),
            },
            file_deps={
                "config/a.yaml": ("pkg.a", "pkg.b"),
                "config/z.yaml": ("pkg.z",),
            },
        )

    def test_cli_write_check_dry_run_and_explain(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(repo / "config/services.yaml", "handler: pkg.plugins.alpha:AlphaHandler\n")
        bindings_file = repo / ".ast-impact-bindings.toml"

        # 1. --check fails when file is missing
        code = main(["--root", str(repo), "--check"])
        assert code == 1
        assert not bindings_file.exists()

        # 2. --dry-run --explain does not write and prints provenance
        code = main(["--root", str(repo), "--dry-run", "--explain"])
        out = capsys.readouterr().out
        assert code == 0
        assert not bindings_file.exists()
        assert "string_refs" in out
        assert "entry_points" in out
        assert "config_files" in out

        # 3. Normal write mode creates .ast-impact-bindings.toml
        code = main(["--root", str(repo)])
        assert code == 0
        assert bindings_file.is_file()
        loaded, ok = load_generated_bindings(repo, DIConfig())
        assert ok is True
        assert "pkg.plugins.alpha" in loaded.module_bindings
        assert "config/services.yaml" in loaded.file_deps

        # 4. --check succeeds when up to date
        code = main(["--root", str(repo), "--check"])
        assert code == 0

        # 5. --check fails when stale
        bindings_file.write_text("schema_version = 1\n", encoding="utf-8")
        code = main(["--root", str(repo), "--check"])
        assert code == 1

    def test_sync_bindings_skips_when_bindings_file_empty(self, tmp_path: Path) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(
            repo / "pyproject.toml",
            '[tool.pytest_ast_impact.di]\nbindings_file = ""\n',
        )
        code, msg = sync_bindings(repo)
        assert code == 0
        assert msg
        assert not (repo / ".ast-impact-bindings.toml").exists()

    def test_cli_returns_nonzero_on_config_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _make_sample_repo(tmp_path)
        _write(
            repo / "pyproject.toml",
            '[tool.pytest_ast_impact.di]\nsync_scanners = ["bad_scanner"]\n',
        )
        code = main(["--root", str(repo)])
        err = capsys.readouterr().err
        assert code == 2
        assert "bad_scanner" in err

    def test_sync_creates_parent_dirs_and_never_modifies_pyproject(self, tmp_path: Path) -> None:
        repo = _make_sample_repo(tmp_path)
        pyproject_path = repo / "pyproject.toml"
        _write(
            pyproject_path,
            ('[tool.pytest_ast_impact.di]\nbindings_file = "meta/generated/bindings.toml"\n'),
        )
        before_pyproject = pyproject_path.read_text(encoding="utf-8")

        code1, msg1 = sync_bindings(repo)
        assert code1 == 0
        assert "wrote" in msg1
        target = repo / "meta/generated/bindings.toml"
        assert target.is_file()
        assert pyproject_path.read_text(encoding="utf-8") == before_pyproject

        # Second run is a no-op ("up to date")
        code2, msg2 = sync_bindings(repo)
        assert code2 == 0
        assert "up to date" in msg2

    def test_synced_bindings_drive_impact_graph_selection(self, tmp_path: Path) -> None:
        from pytest_ast_impact.graph import analyze_impact_graph

        repo = _make_sample_repo(tmp_path)
        config_file = _write(
            repo / "config/services.yaml",
            "handler: pkg.plugins.alpha:AlphaHandler\n",
        )
        _write(
            repo / "tests/test_unrelated.py",
            "def test_unrelated():\n    assert True\n",
        )

        assert main(["--root", str(repo)]) == 0
        generated, loaded = load_generated_bindings(repo, DIConfig())
        assert loaded is True

        # Editing config/services.yaml selects tests/test_loader.py via file_deps + module_bindings
        selected, _ = analyze_impact_graph(
            changed_files=frozenset({config_file.resolve()}),
            worktree_root=repo,
            src_roots=[repo / "src"],
            test_roots=[repo / "tests"],
            di_cfg=DIConfig(),
            generated_bindings=generated,
        )
        assert (repo / "tests/test_loader.py").resolve() in selected
        assert (repo / "tests/test_unrelated.py").resolve() not in selected

        # Editing src/pkg/plugins/alpha.py selects tests/test_loader.py via string_refs binding
        selected_alpha, _ = analyze_impact_graph(
            changed_files=frozenset({(repo / "src/pkg/plugins/alpha.py").resolve()}),
            worktree_root=repo,
            src_roots=[repo / "src"],
            test_roots=[repo / "tests"],
            di_cfg=DIConfig(),
            generated_bindings=generated,
        )
        assert (repo / "tests/test_loader.py").resolve() in selected_alpha
        assert (repo / "tests/test_unrelated.py").resolve() not in selected_alpha
