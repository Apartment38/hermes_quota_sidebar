"""Cache, cooldown and snapshot tests for the monitor and plugin API helpers."""

from __future__ import annotations

import json

from conftest import providers as up


def _ok(pid="venice", value=3.0):
    provider = up._provider(pid, "Venice AI", "API credits", source="test")
    provider["balances"] = [{"label": "USD balance", "value": value, "unit": "USD"}]
    return provider


def test_monitor_refreshes_once_and_persists(tmp_path):
    calls = []

    def reader(secrets, config, options=None):
        calls.append(1)
        return [_ok()]

    clock = {"t": 1000.0}
    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: clock["t"])
    snapshot = monitor.get({}, {}, wait=5.0)
    assert [p["id"] for p in snapshot["providers"]] == ["venice"]
    assert snapshot["age_seconds"] == 0
    assert snapshot["refreshing"] is False
    assert len(calls) == 1

    cache = tmp_path / "quota.json"
    assert cache.exists()
    assert oct(cache.stat().st_mode & 0o777) == "0o600"
    stored = json.loads(cache.read_text(encoding="utf-8"))
    assert stored["providers"][0]["balances"][0]["value"] == 3.0

    # Within the interval nothing is re-read.
    clock["t"] += 100
    snapshot = monitor.get({}, {}, wait=5.0)
    assert len(calls) == 1
    assert snapshot["age_seconds"] == 100

    # Past the interval a background refresh runs again.
    clock["t"] += 400
    monitor.get({}, {}, wait=5.0)
    assert len(calls) == 2


def test_monitor_keeps_last_good_reading_on_error(tmp_path):
    state = {"fail": False}

    def reader(secrets, config, options=None):
        if state["fail"]:
            return [up._error_provider("venice", "Venice AI", "API credits", source="test", error="HTTP 503")]
        return [_ok()]

    clock = {"t": 1000.0}
    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: clock["t"])
    monitor.get({}, {}, wait=5.0)

    state["fail"] = True
    clock["t"] += 400
    monitor.get({}, {}, wait=5.0)
    provider = monitor.get({}, {}, wait=5.0)["providers"][0]
    assert provider["status"] == "ok"
    assert provider["stale"] is True
    assert provider["error"] == "HTTP 503"
    assert provider["balances"][0]["value"] == 3.0


def test_monitor_force_respects_cooldown(tmp_path):
    calls = []

    def reader(secrets, config, options=None):
        calls.append(1)
        return [_ok()]

    clock = {"t": 1000.0}
    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: clock["t"])
    monitor.get({}, {}, force=True, wait=5.0)
    assert len(calls) == 1
    # A second forced refresh 2 s later is coalesced by the cooldown.
    clock["t"] += 2
    monitor.get({}, {}, force=True, wait=5.0)
    assert len(calls) == 1
    clock["t"] += 20
    monitor.get({}, {}, force=True, wait=5.0)
    assert len(calls) == 2


def test_monitor_loads_disk_cache_without_reading_providers(tmp_path):
    calls = []

    def reader(secrets, config, options=None):
        calls.append(1)
        return [_ok()]

    first = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: 1000.0)
    first.get({}, {}, wait=5.0)
    assert len(calls) == 1

    second = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: 1010.0)
    snapshot = second.get({}, {}, wait=5.0)
    assert [p["id"] for p in snapshot["providers"]] == ["venice"]
    assert len(calls) == 1  # served from the cache file


def test_monitor_stale_flag_after_two_intervals(tmp_path):
    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=lambda s, c, options=None: [_ok()], clock=lambda: 1000.0)
    monitor.get({}, {}, wait=5.0, interval=60)
    snapshot = up.decorate(monitor._snapshot, now=1130.0, refreshing=False, refresh_interval=60)
    assert snapshot["stale"] is True
    fresh = up.decorate(monitor._snapshot, now=1060.0, refreshing=False, refresh_interval=60)
    assert fresh["stale"] is False


def test_decorate_empty_snapshot():
    snapshot = up.decorate(None, now=1000.0, refreshing=True, refresh_interval=300)
    assert snapshot["providers"] == []
    assert snapshot["refreshing"] is True
    assert snapshot["stale"] is True
    assert snapshot["refreshed_at"] is None


def test_build_snapshot_has_no_credentials(tmp_path):
    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=lambda s, c, options=None: [_ok()], clock=lambda: 1000.0)
    snapshot = monitor.get({}, {}, wait=5.0)
    text = json.dumps(snapshot)
    for needle in ("api_key", "token", "secret", "Authorization", "Cookie"):
        assert needle not in text


def test_plugin_api_helpers():
    fastapi = __import__("pytest").importorskip("fastapi")
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("quota_sidebar_api_test", root / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module._interval({}) == 300
    assert module._interval({"refresh_seconds": 5}) == 60
    assert module._interval({"refresh_seconds": 99999}) == 3600
    assert module._chip_cycle({}) == 10
    assert module._chip_cycle({"chip_cycle_seconds": 0}) == 0
    assert module._chip_cycle({"chip_cycle_seconds": -5}) == 0
    assert module._chip_cycle({"chip_cycle_seconds": 99999}) == 3600
    assert module._hidden({"hidden_providers": ["Venice", " nous "]}) == {"venice", "nous"}
    assert module._hidden({"hidden_providers": "venice"}) == set()

    snapshot = {"providers": [{"id": "venice"}, {"id": "nous"}]}
    assert [p["id"] for p in module._filtered(snapshot, {"venice"})["providers"]] == ["nous"]
    assert module._filtered(snapshot, set()) is snapshot

    core = module._core()
    assert core.PLUGIN_ID == "quota-sidebar"
    assert module._core() is core
    health = module.health()
    assert health["ok"] is True
    assert health["version"] == core.VERSION

def test_monitor_applies_provider_order(tmp_path):
    def reader(secrets, config, options=None):
        return [
            up._provider("a", "A", "", source="test"),
            up._provider("b", "B", "", source="test"),
            up._provider("c", "C", "", source="test"),
        ]

    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: 1000.0)
    snapshot = monitor.get({}, {}, wait=5.0, order=["c"])
    assert [p["id"] for p in snapshot["providers"]] == ["c", "a", "b"]


def test_monitor_annotates_venice_renewal_between_readings(tmp_path):
    state = {"usd": 5.0}

    def reader(secrets, config, options=None):
        provider = up._provider("venice", "Venice AI", "API credits", source="test")
        provider["balances"] = [{"label": "USD balance", "value": state["usd"], "unit": "USD"}]
        return [provider]

    clock = {"t": 1000.0}
    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: clock["t"])
    monitor.get({}, {}, wait=5.0)
    state["usd"] = 12.0
    clock["t"] += 400
    monitor.get({}, {}, wait=5.0)
    provider = monitor.get({}, {}, wait=5.0)["providers"][0]
    assert provider["events"][0]["label"] == "USD balance renewed"
    assert provider["events"][0]["detail"] == "+$7.00"


def _load_api_module():
    import importlib.util
    from pathlib import Path

    __import__("pytest").importorskip("fastapi")
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("quota_sidebar_api_test", root / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plugin_api_order_helper():
    module = _load_api_module()
    assert module._order({"provider_order": [" venice ", "", "nous"]}) == ["venice", "nous"]
    assert module._order({}) == []
    assert module._order({"provider_order": "venice"}) == []


def test_plugin_api_snapshot_applies_order_and_hidden(monkeypatch, tmp_path):
    module = _load_api_module()

    def reader(secrets, config, options=None):
        return [
            up._provider("a", "A", "", source="test"),
            up._provider("b", "B", "", source="test"),
            up._provider("c", "C", "", source="test"),
        ]

    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: 1000.0)
    monkeypatch.setattr(module, "_MONITOR", monitor)
    monkeypatch.setattr(module, "_settings", lambda: ({}, {"provider_order": ["c"], "hidden_providers": ["b"]}))
    snapshot = module.usage()
    assert [p["id"] for p in snapshot["providers"]] == ["c", "a"]


def test_connect_start_hides_the_device_secret(monkeypatch):
    module = _load_api_module()
    core = module._core()
    monkeypatch.setattr(core, "opendesign_device_start", lambda: {
        "device_id": "dev1",
        "device_secret": "super-secret-device-token",
        "user_code": "ABCD-1234",
        "activation_url": "https://open-design.ai/cloud/device?code=ABCD-1234",
        "interval": 2,
        "expires_at": "2026-12-22T21:00:00Z",
        "expires_ts": 4102444800.0,
    })
    started = module.opendesign_connect_start()
    assert started["ok"] is True
    assert started["device_id"] == "dev1"
    assert started["user_code"] == "ABCD-1234"
    assert "device_secret" not in started
    assert "super-secret-device-token" not in json.dumps(started)


def test_connect_status_stores_control_key_and_never_returns_it(monkeypatch):
    import sys
    import types

    module = _load_api_module()
    core = module._core()
    monkeypatch.setattr(core, "opendesign_device_start", lambda: {
        "device_id": "dev1",
        "device_secret": "secret-1",
        "user_code": "ABCD-1234",
        "activation_url": "https://open-design.ai/cloud/device",
        "interval": 2,
        "expires_at": "2026-12-22T21:00:00Z",
        "expires_ts": 4102444800.0,
    })
    module.opendesign_connect_start()

    stored = {}
    fake_config = types.ModuleType("hermes_cli.config")
    fake_config.require_env_writable = lambda key, action: None
    fake_config.save_env_value = lambda key, value: stored.__setitem__(key, value)
    fake_config.load_config_readonly = lambda: {}
    fake_cli = types.ModuleType("hermes_cli")
    fake_cli.__path__ = []
    fake_cli.config = fake_config
    fake_constants = types.ModuleType("hermes_constants")
    fake_constants.get_hermes_home = lambda: "/tmp/hermes"
    fake_agent = types.ModuleType("agent")
    fake_agent.__path__ = []
    fake_secret = types.ModuleType("agent.secret_scope")
    fake_secret.get_secret = lambda name: None
    fake_secret.refresh_installed_secret_scope = lambda home: True
    fake_agent.secret_scope = fake_secret
    for name, mod in {
        "hermes_cli": fake_cli,
        "hermes_cli.config": fake_config,
        "hermes_constants": fake_constants,
        "agent": fake_agent,
        "agent.secret_scope": fake_secret,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    monkeypatch.setattr(module, "_snapshot", lambda **kwargs: {"providers": []})
    monkeypatch.setattr(core, "opendesign_device_poll", lambda device_id, secret: ("pending", None))
    assert module.opendesign_connect_status(device_id="dev1")["status"] == "pending"
    assert stored == {}

    monkeypatch.setattr(core, "opendesign_device_poll", lambda device_id, secret: ("connected", "vela_ctrl_live"))
    result = module.opendesign_connect_status(device_id="dev1")
    assert result == {"ok": True, "status": "connected"}
    assert stored == {"QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY": "vela_ctrl_live"}
    assert "vela_ctrl_live" not in json.dumps(result)
    assert module.opendesign_connect_status(device_id="dev1")["status"] == "unknown"


def test_connect_status_reports_errors(monkeypatch):
    module = _load_api_module()
    core = module._core()
    monkeypatch.setattr(core, "opendesign_device_start", lambda: {
        "device_id": "dev2",
        "device_secret": "secret-2",
        "user_code": "WXYZ-0000",
        "activation_url": "https://open-design.ai/cloud/device",
        "interval": 2,
        "expires_at": "2026-12-22T21:00:00Z",
        "expires_ts": 4102444800.0,
    })
    module.opendesign_connect_start()
    monkeypatch.setattr(core, "opendesign_device_poll", lambda device_id, secret: ("error", "the sign-in request expired — start again"))
    result = module.opendesign_connect_status(device_id="dev2")
    assert result["status"] == "error"
    assert "expired" in result["error"]
    assert module.opendesign_connect_status(device_id="dev2")["status"] == "unknown"

def test_plugin_api_options_helper():
    module = _load_api_module()
    assert module._options({"venice_rollover_day": 15, "opendesign_rollover_day": "3"}) == {
        "venice_rollover_day": 15,
        "opendesign_rollover_day": 3,
    }
    assert module._options({"venice_rollover_day": 99})["venice_rollover_day"] == 0
    assert module._options({}) == {"venice_rollover_day": 0, "opendesign_rollover_day": 0}


def test_monitor_forwards_options_to_reader(tmp_path):
    seen = {}

    def reader(secrets, config, options=None):
        seen["options"] = options
        return [up._provider("venice", "Venice AI", "API credits", source="test")]

    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: 1000.0)
    monitor.get({}, {}, wait=5.0, options={"venice_rollover_day": 15})
    assert seen["options"] == {"venice_rollover_day": 15}

def test_save_and_read_order_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "order_path", lambda: tmp_path / "order.json")
    assert up.read_saved_order() == []
    cleaned = up.save_order(["Venice", "nous", "venice", "../x", "open-design", 7, ""])
    assert cleaned == ["venice", "nous", "open-design"]
    assert up.read_saved_order() == ["venice", "nous", "open-design"]
    assert json.loads((tmp_path / "order.json").read_text()) == {"order": ["venice", "nous", "open-design"]}
    assert up.save_order("not-a-list") == []


def test_order_endpoint_saves_and_usage_applies_it(monkeypatch, tmp_path):
    module = _load_api_module()
    core = module._core()
    monkeypatch.setattr(core, "order_path", lambda: tmp_path / "order.json")

    def reader(secrets, config, options=None):
        return [
            up._provider("a", "A", "", source="test"),
            up._provider("b", "B", "", source="test"),
            up._provider("c", "C", "", source="test"),
        ]

    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=reader, clock=lambda: 1000.0)
    monkeypatch.setattr(module, "_MONITOR", monitor)
    monkeypatch.setattr(module, "_settings", lambda: ({}, {"hidden_providers": ["b"]}))
    assert module.set_order({"order": ["c", "a", "b"]}) == {"ok": True, "order": ["c", "a", "b"]}
    assert [p["id"] for p in module.usage()["providers"]] == ["c", "a"]
    snap = module.usage(include_hidden=True)
    assert [p["id"] for p in snap["providers"]] == ["c", "a", "b"]
    assert snap["hidden"] == ["b"]


def test_order_falls_back_to_the_legacy_setting(monkeypatch, tmp_path):
    module = _load_api_module()
    core = module._core()
    monkeypatch.setattr(core, "order_path", lambda: tmp_path / "missing.json")
    assert module._order({"provider_order": [" venice ", "", "nous"]}) == ["venice", "nous"]

def _fake_hermes_modules(monkeypatch, stored):
    import sys
    import types

    fake_config = types.ModuleType("hermes_cli.config")
    fake_config.require_env_writable = lambda key, action: None
    fake_config.save_env_value = lambda key, value: stored.__setitem__(key, value)
    fake_config.remove_env_value = lambda key: stored.pop(key, None) is not None
    fake_config.get_env_value = lambda key: stored.get(key)
    fake_config.load_config_readonly = lambda: {}
    fake_cli = types.ModuleType("hermes_cli")
    fake_cli.__path__ = []
    fake_cli.config = fake_config
    fake_constants = types.ModuleType("hermes_constants")
    fake_constants.get_hermes_home = lambda: "/tmp/hermes"
    fake_agent = types.ModuleType("agent")
    fake_agent.__path__ = []
    fake_secret = types.ModuleType("agent.secret_scope")
    fake_secret.get_secret = lambda name: stored.get(name)
    fake_secret.refresh_installed_secret_scope = lambda home: True
    fake_agent.secret_scope = fake_secret
    for name, mod in {
        "hermes_cli": fake_cli,
        "hermes_cli.config": fake_config,
        "hermes_constants": fake_constants,
        "agent": fake_agent,
        "agent.secret_scope": fake_secret,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)


def test_settings_state_lists_preferences_and_secret_presence(monkeypatch):
    module = _load_api_module()
    stored = {"VENICE_API_KEY": "venice-secret-value"}
    _fake_hermes_modules(monkeypatch, stored)
    monkeypatch.setattr(
        module,
        "_settings",
        lambda: ({}, {"refresh_seconds": 120, "venice_rollover_day": 15, "hidden_providers": ["nous"]}),
    )
    state = module.settings_state()
    assert state["ok"] is True
    assert state["settings"] == {
        "refresh_seconds": 120,
        "chip_cycle_seconds": 10,
        "venice_rollover_day": 15,
        "opendesign_rollover_day": 0,
        "hidden_providers": ["nous"],
    }
    by_key = {field["key"]: field for field in state["secrets"]}
    assert by_key["venice_api_key"]["has_value"] is True
    assert by_key["opendesign_cookie"]["has_value"] is False
    assert "venice-secret-value" not in json.dumps(state)


def test_set_secrets_writes_and_clears_without_echoing_values(monkeypatch):
    module = _load_api_module()
    stored = {"VENICE_API_KEY": "old"}
    _fake_hermes_modules(monkeypatch, stored)
    monkeypatch.setattr(module, "_snapshot", lambda **kwargs: {"providers": []})

    result = module.set_secrets({"set": {"opendesign_control_key": "  vela_ctrl_abc  "}, "clear": ["venice_api_key"]})
    assert result["ok"] is True
    assert stored == {"QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY": "vela_ctrl_abc"}
    assert "vela_ctrl_abc" not in json.dumps(result)
    by_key = {field["key"]: field for field in result["secrets"]}
    assert by_key["opendesign_control_key"]["has_value"] is True
    assert by_key["venice_api_key"]["has_value"] is False

    # unknown keys and blank values are ignored
    module.set_secrets({"set": {"not_a_field": "x", "opencode_zen_api_key": "   "}})
    assert stored == {"QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY": "vela_ctrl_abc"}

def test_save_settings_roundtrip_and_clamping(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "settings_path", lambda: tmp_path / "settings.json")
    assert up.read_saved_settings() == {}
    saved = up.save_settings({"refresh_seconds": 5, "chip_cycle_seconds": -3, "venice_rollover_day": 99, "opendesign_rollover_day": "12", "hidden_providers": ["Nous", "nous", "../x"], "bogus": 1})
    assert saved == {
        "refresh_seconds": 60,
        "chip_cycle_seconds": 0,
        "venice_rollover_day": 31,
        "opendesign_rollover_day": 12,
        "hidden_providers": ["nous"],
    }
    assert up.read_saved_settings() == saved
    # a later save merges instead of replacing untouched keys
    assert up.save_settings({"refresh_seconds": 900})["venice_rollover_day"] == 31
    assert up.save_settings("not-a-dict")["refresh_seconds"] == 900


def test_settings_endpoints_save_and_return_preferences(monkeypatch, tmp_path):
    module = _load_api_module()
    core = module._core()
    monkeypatch.setattr(core, "settings_path", lambda: tmp_path / "settings.json")
    monkeypatch.setattr(module, "_settings", lambda: ({}, core.read_saved_settings()))
    stored = {}
    _fake_hermes_modules(monkeypatch, stored)

    result = module.set_settings({"values": {"refresh_seconds": 120, "chip_cycle_seconds": 25, "venice_rollover_day": 15, "hidden_providers": ["nous"]}})
    assert result["ok"] is True
    assert result["settings"] == {
        "refresh_seconds": 120,
        "chip_cycle_seconds": 25,
        "venice_rollover_day": 15,
        "opendesign_rollover_day": 0,
        "hidden_providers": ["nous"],
    }
    assert module.settings_state()["settings"] == result["settings"]
