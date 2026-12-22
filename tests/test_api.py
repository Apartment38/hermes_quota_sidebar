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

    def reader(secrets, config):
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

    def reader(secrets, config):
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

    def reader(secrets, config):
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

    def reader(secrets, config):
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
    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=lambda s, c: [_ok()], clock=lambda: 1000.0)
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
    monitor = up.UsageMonitor(cache_dir=tmp_path, reader=lambda s, c: [_ok()], clock=lambda: 1000.0)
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