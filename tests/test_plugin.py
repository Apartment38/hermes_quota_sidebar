"""Registration contract tests: fake ctx, no Hermes, no network."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class FakeCtx:
    def __init__(self):
        self.tools = {}
        self.skills = {}
        self.hooks = {}

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None,
                      is_async=False, description="", emoji="", override=False):
        assert name not in self.tools, f"duplicate tool {name}"
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_skill(self, name, path, description="", frontmatter=None):
        assert Path(path).is_file()
        self.skills[name] = Path(path)

    def register_hook(self, hook_name, callback, *, hold_stream=False):
        self.hooks[hook_name] = callback


def _load_plugin():
    spec = importlib.util.spec_from_file_location("quota_sidebar_plugin", ROOT / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _manifest():
    return yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))


def test_registered_tools_match_manifest():
    ctx = FakeCtx()
    _load_plugin().register(ctx)
    assert sorted(ctx.tools) == sorted(_manifest()["provides_tools"])
    assert sorted(ctx.hooks) == sorted(_manifest().get("provides_hooks") or [])


def test_schema_shape_is_closed():
    ctx = FakeCtx()
    _load_plugin().register(ctx)
    schema = ctx.tools["quota_sidebar"]["schema"]
    assert schema["parameters"]["additionalProperties"] is False
    assert schema["parameters"]["properties"]["op"]["enum"] == ["read", "refresh"]
    assert ctx.tools["quota_sidebar"]["toolset"] == "quota-sidebar"


def test_handler_rejects_unknown_op():
    ctx = FakeCtx()
    _load_plugin().register(ctx)
    result = json.loads(ctx.tools["quota_sidebar"]["handler"]({"op": "spend"}))
    assert result["ok"] is False
    assert result["code"] == "bad_op"
    assert result["fix"]


def test_handler_returns_json_string_on_error(monkeypatch):
    plugin = _load_plugin()

    def boom(*_args, **_kwargs):
        raise RuntimeError("no backend")

    monkeypatch.setattr(plugin, "_core", boom)
    result = plugin._handler({"op": "read"})
    assert isinstance(result, str)
    parsed = json.loads(result)
    assert parsed["ok"] is False
    assert parsed["code"] == "usage_unavailable"


def test_manifest_has_no_duplicate_keys():
    # ruamel's safe loader rejects duplicate mapping keys instead of silently keeping the last one.
    yaml_rt = __import__("pytest").importorskip("ruamel.yaml")
    loader = yaml_rt.YAML(typ="safe", pure=True)
    data = loader.load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert isinstance(data["version"], str), "quote the version"
    assert data["name"] == "quota-sidebar"
    assert data["manifest_version"] == 2


def test_manifest_has_no_schema_form_so_the_settings_entry_is_one_page():
    # The desktop folds a config_schema form under a plugin's settings page as an
    # extra "Agent settings" sub-page ("2 pages"); the plugin's own page carries
    # every setting, so the manifest declares no config_schema.
    manifest = _manifest()
    assert "config_schema" not in manifest
    core = _load_plugin()._core()
    assert "QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY" in core.SECRET_NAMES
    assert "QUOTA_SIDEBAR_OPENCODE_COOKIE" in core.SECRET_NAMES


def test_dashboard_manifest_points_at_plugin_api():
    data = json.loads((ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
    assert data["name"] == "quota-sidebar"
    assert data["api"] == "plugin_api.py"
    assert (ROOT / "dashboard" / "plugin_api.py").is_file()