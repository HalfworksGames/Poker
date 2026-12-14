"""Tests for layered global config loading in ``poker.config``.

The global layers (``/etc/poker/config.json`` and the XDG layer) are
redirected by the autouse ``_isolate_global_config`` fixture in conftest,
so these tests never touch the real filesystem outside ``tmp_path``.
"""

import json
from pathlib import Path

import pytest

from poker import config


def _write(path: Path, data: dict) -> None:
    """Write *data* as JSON to *path*, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _write_raw(path: Path, text: str) -> None:
    """Write raw *text* to *path*, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture()
def layers(tmp_path: Path, monkeypatch) -> dict:
    """Set up writable locations for all three layers and chdir into the local one."""
    etc_path = tmp_path / "etc-poker" / "config.json"  # matches conftest redirect
    xdg_path = tmp_path / "xdg-poker" / "poker" / "config.json"  # matches conftest redirect
    local_dir = tmp_path / "cwd"
    local_dir.mkdir()
    monkeypatch.chdir(local_dir)
    return {"etc": etc_path, "xdg": xdg_path, "local_dir": local_dir}


class TestThreeLayerMerge:
    def test_all_three_layers_merge_with_local_winning(self, layers):
        """Config from /etc, XDG, and local all merge; local values win."""
        _write(layers["etc"], {
            "acp": {"command": ["kimi", "acp"], "timeout": 100},
            "projects": {"ETC": "/etc/project"},
        })
        _write(layers["xdg"], {
            "acp": {"timeout": 200},
            "projects": {"XDG": "/xdg/project"},
        })
        _write(layers["local_dir"] / "config.json", {
            "acp": {"command": ["local-agent", "acp"]},
            "projects": {"LOCAL": "/local/project"},
        })

        result = config.load_config()

        # Local acp.command wins over /etc
        assert result["acp"]["command"] == ["local-agent", "acp"]
        # XDG acp.timeout wins over /etc
        assert result["acp"]["timeout"] == 200
        # All projects are preserved (different keys, deep-merged)
        assert result["projects"]["ETC"] == "/etc/project"
        assert result["projects"]["XDG"] == "/xdg/project"
        assert result["projects"]["LOCAL"] == "/local/project"

    def test_local_only_matches_previous_behavior(self, layers):
        """With only a local config.json (no /etc, no XDG), result is identical to old behavior."""
        local_config = {
            "acp": {"command": ["kimi", "acp"]},
            "projects": {"PRJ": "/path/to/project"},
        }
        _write(layers["local_dir"] / "config.json", local_config)

        result = config.load_config()
        assert result == local_config


class TestMissingFiles:
    def test_no_files_returns_empty(self, layers):
        """When no config files exist at any layer, load_config returns {}."""
        result = config.load_config()
        assert result == {}

    def test_missing_global_layers_skipped(self, layers):
        """Missing /etc and XDG files are silently skipped; local is still loaded."""
        _write(layers["local_dir"] / "config.json", {"key": "local-only"})
        result = config.load_config()
        assert result == {"key": "local-only"}

    def test_missing_etc_present_xdg(self, layers):
        """When /etc is missing but XDG exists, XDG is loaded."""
        _write(layers["xdg"], {"from_xdg": True})
        result = config.load_config()
        assert result == {"from_xdg": True}

    def test_missing_xdg_present_etc(self, layers):
        """When XDG is missing but /etc exists, /etc is loaded."""
        _write(layers["etc"], {"from_etc": True})
        result = config.load_config()
        assert result == {"from_etc": True}


class TestXDGFallback:
    def test_xdg_config_home_unset_falls_back_to_home(self, tmp_path: Path, monkeypatch):
        """When XDG_CONFIG_HOME is unset, the XDG layer falls back to ~/.config/poker/config.json."""
        home = tmp_path / "home"
        home.mkdir()
        xdg_fallback = home / ".config" / "poker" / "config.json"
        _write(xdg_fallback, {"from_home": True})

        monkeypatch.setattr(config, "ETC_CONFIG_PATH", tmp_path / "no-etc" / "config.json")
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setenv("HOME", str(home))
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        monkeypatch.chdir(cwd)

        result = config.load_config()
        assert result == {"from_home": True}

    def test_xdg_config_home_set_used_directly(self, layers):
        """When XDG_CONFIG_HOME is set, that directory is used (conftest sets it)."""
        _write(layers["xdg"], {"from_xdg_env": True})
        result = config.load_config()
        assert result == {"from_xdg_env": True}


class TestMalformedLayers:
    def test_malformed_etc_skipped(self, layers):
        """A malformed /etc config file is skipped; other files still apply."""
        _write_raw(layers["etc"], "{ this is not valid json")
        _write(layers["xdg"], {"from_xdg": True})

        assert config.load_config() == {"from_xdg": True}

    def test_malformed_xdg_skipped(self, layers):
        """A malformed XDG config file is skipped; other files still apply."""
        _write(layers["etc"], {"from_etc": True})
        _write_raw(layers["xdg"], "{ this is not valid json")

        assert config.load_config() == {"from_etc": True}

    def test_non_object_file_skipped(self, layers):
        """A JSON array (not an object) is treated like a malformed file."""
        _write(layers["etc"], {"from_etc": True})
        _write_raw(layers["xdg"], '["valid", "json", "but", "not", "an", "object"]')

        assert config.load_config() == {"from_etc": True}

    def test_malformed_local_skipped(self, layers):
        """A malformed local config.json is skipped; other files still apply."""
        _write(layers["xdg"], {"from_xdg": True})
        _write_raw(layers["local_dir"] / "config.json", "{ this is not valid json")

        assert config.load_config() == {"from_xdg": True}

    def test_non_object_local_skipped(self, layers):
        """A JSON array (not an object) in the local config.json is skipped."""
        _write(layers["xdg"], {"from_xdg": True})
        _write_raw(layers["local_dir"] / "config.json", '["array", "not", "object"]')

        assert config.load_config() == {"from_xdg": True}

    def test_all_files_broken_returns_empty(self, layers):
        """When every config file is broken, the result is an empty config, not a crash."""
        _write_raw(layers["etc"], "{ broken")
        _write_raw(layers["xdg"], "{ broken")
        _write_raw(layers["local_dir"] / "config.json", "{ broken")

        assert config.load_config() == {}


class TestCachingSemantics:
    def test_lru_cache_caches_result(self, layers):
        """Second call returns cached result even if file changes on disk."""
        _write(layers["local_dir"] / "config.json", {"version": 1})
        first = config.load_config()
        assert first == {"version": 1}

        # Modify the file on disk
        _write(layers["local_dir"] / "config.json", {"version": 2})
        second = config.load_config()
        # Still the cached version
        assert second == {"version": 1}

    def test_cache_clear_allows_reload(self, layers):
        """After cache_clear(), load_config re-reads the files."""
        _write(layers["local_dir"] / "config.json", {"version": 1})
        config.load_config()

        _write(layers["local_dir"] / "config.json", {"version": 2})
        config.load_config.cache_clear()
        result = config.load_config()
        assert result == {"version": 2}