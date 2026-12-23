"""Reader and parser tests with synthetic payloads. No network, no subprocess, no browser."""

from __future__ import annotations

import json
import socket
import sys
import types
from types import SimpleNamespace

import pytest

from conftest import providers as up


# --------------------------------------------------------------------------- #
# Value helpers
# --------------------------------------------------------------------------- #


def test_window_clamps_and_formats():
    window = up._window("Session", 89.04, "2026-12-22T20:22:26+00:00")
    assert window["used_percent"] == 89.0
    assert window["remaining_percent"] == 11.0
    assert window["reset_at"] == "2026-12-22T20:22:26Z"
    assert up._window("Weekly", 150)["used_percent"] == 100.0
    assert up._window("Weekly", -5)["used_percent"] == 0.0


def test_iso_rejects_epoch_placeholder_and_garbage():
    assert up._iso("1970-01-01T00:00:00Z") is None
    assert up._iso("not a date") is None
    assert up._iso("") is None
    assert up._iso(1797961439).startswith("2026-12-22T")


def test_balance_skips_missing_values():
    assert up._balance("Credits", "4.58")["value"] == 4.58
    assert up._balance("Credits", None) is None
    assert up._balance("Credits", "n/a") is None


def test_find_int_searches_nested_payloads():
    payload = {"codingPlan": {"resetCards": {"available": 2}}, "other": [{"resetCardsAvailable": 3}]}
    assert up._find_int(payload, ("resetCardsAvailable", "resetCards")) == 3
    assert up._find_int({"x": 1}, ("missing",)) is None


# --------------------------------------------------------------------------- #
# Safe fetch guard
# --------------------------------------------------------------------------- #


def test_safe_get_rejects_plain_http():
    with pytest.raises(up.FetchError):
        up.safe_get("http://api.venice.ai/api/v1/api_keys/rate_limits")


def test_safe_get_rejects_userinfo():
    with pytest.raises(up.FetchError):
        up.safe_get("https://user:pass@api.venice.ai/x")


def test_global_address_rejects_private(monkeypatch):
    monkeypatch.setattr(
        up.socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    with pytest.raises(up.FetchError):
        up._global_address("api.venice.ai", 443)


def test_global_address_fails_closed_on_mixed_answers(monkeypatch):
    monkeypatch.setattr(
        up.socket, "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
        ],
    )
    with pytest.raises(up.FetchError):
        up._global_address("api.venice.ai", 443)


def test_global_address_picks_public(monkeypatch):
    monkeypatch.setattr(
        up.socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    assert up._global_address("api.venice.ai", 443) == "93.184.216.34"


# --------------------------------------------------------------------------- #
# Venice
# --------------------------------------------------------------------------- #


def test_venice_reader_parses_balances(monkeypatch):
    body = json.dumps({
        "data": {
            "accessPermitted": True,
            "apiTier": {"id": "paid"},
            "balances": {"USD": 8.93, "DIEM": 0, "BUNDLED_CREDITS": 0},
            "nextEpochBegins": "2026-12-23T00:00:00.000Z",
            "keyExpiration": None,
        }
    }).encode()
    seen = {}

    def fake_get(url, *, headers=None, **kwargs):
        seen["url"] = url
        seen["auth"] = (headers or {}).get("Authorization")
        return 200, body

    monkeypatch.setattr(up, "safe_get", fake_get)
    provider = up._read_venice({"VENICE_API_KEY": "venice-key"}, {})
    assert provider["status"] == "ok"
    assert provider["plan"] == "Paid"
    assert provider["balances"][0] == {"label": "USD balance", "value": 8.93, "unit": "USD"}
    assert provider["resets"][0]["reset_at"] == "2026-12-23T00:00:00Z"
    assert seen["url"] == up.VENICE_RATE_LIMITS_URL
    assert seen["auth"] == "Bearer venice-key"
    assert "venice-key" not in json.dumps(provider)


def test_venice_without_key_is_hidden():
    assert up._read_venice({}, {}) is None


def test_venice_401_is_an_error_without_the_key(monkeypatch):
    monkeypatch.setattr(up, "safe_get", lambda url, **kw: (401, b"{}"))
    provider = up._read_venice({"VENICE_API_KEY": "super-secret-key"}, {})
    assert provider["status"] == "error"
    assert "super-secret-key" not in json.dumps(provider)


# --------------------------------------------------------------------------- #
# Google One AI / Antigravity
# --------------------------------------------------------------------------- #


def test_antigravity_parses_agy_usage(monkeypatch):
    payload = {
        "status": "SUCCESS",
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": 0.8, "reset_time": "2026-12-25T04:31:57Z"},
                            {"window": "5h", "remaining_fraction": 0.64, "reset_time": "2026-12-22T22:28:37Z"},
                        ],
                    },
                    {"name": "Claude and GPT models", "buckets": [{"window": "5h", "remaining_fraction": 1}]},
                ]
            }
        },
    }
    monkeypatch.setattr(up.shutil, "which", lambda name: "/usr/bin/agy")
    monkeypatch.setattr(up, "run_agy_usage", lambda exe: payload)
    provider = up._read_antigravity({}, {})
    assert provider["status"] == "ok"
    labels = [w["label"] for w in provider["windows"]]
    # Each model group stays together, its 5-hour meter above its weekly meter.
    assert labels == ["Gemini Models · 5-hour", "Gemini Models · Weekly", "Claude and GPT models · 5-hour"]
    assert provider["windows"][0]["used_percent"] == 36.0
    assert provider["windows"][1]["used_percent"] == 20.0
    assert provider["windows"][2]["used_percent"] == 0.0
    assert "reset_at" not in provider["windows"][2]


def test_antigravity_hidden_without_cli(monkeypatch):
    monkeypatch.setattr(up.shutil, "which", lambda name: None)
    assert up._read_antigravity({}, {}) is None


def test_agy_env_is_minimal(monkeypatch):
    monkeypatch.setenv("VENICE_API_KEY", "sentinel-secret")
    monkeypatch.setenv("OPENROUTER_API_KEY", "another-secret")
    env = up._agy_env("marker-1")
    assert env["AGY_USAGE_PROBE"] == "marker-1"
    assert "VENICE_API_KEY" not in env
    assert "OPENROUTER_API_KEY" not in env
    assert "HOME" in env and "PATH" in env


def test_antigravity_error_status(monkeypatch):
    monkeypatch.setattr(up.shutil, "which", lambda name: "/usr/bin/agy")
    monkeypatch.setattr(up, "run_agy_usage", lambda exe: {"status": "UNAUTHENTICATED"})
    provider = up._read_antigravity({}, {})
    assert provider["status"] == "error"
    assert "UNAUTHENTICATED" in provider["error"]


# --------------------------------------------------------------------------- #
# OpenDesign
# --------------------------------------------------------------------------- #


def test_opendesign_needs_setup_without_credential():
    provider = up._read_opendesign({}, {"custom_providers": [{"name": "open-design.ai"}]})
    assert provider["status"] == "needs_setup"
    assert provider["links"][0]["url"] == up.LINK_OPENDESIGN


def test_opendesign_hidden_when_not_configured():
    assert up._read_opendesign({}, {}) is None


def test_opendesign_control_key_reads_preflight_and_wallet(monkeypatch):
    responses = {
        "/api/v1/workspaces": {"items": [{"workspaceId": "ws_1", "workspaceType": "personal", "isDefault": True}]},
        "/api/v1/workspaces/ws_1/billing/preflight": {
            "workspaceId": "ws_1",
            "balanceUsd": 11.73,
            "codingPlan": {
                "eligible": True,
                "tier": "Plus",
                "windows": [
                    {"durationSeconds": 18000, "usedCredits": "1200", "limitCredits": "5000", "resetsAt": "2026-12-22T21:00:00Z"},
                    {"durationSeconds": 604800, "usedCredits": "9000", "limitCredits": "15000", "resetsAt": "2026-12-25T04:00:00Z"},
                ],
            },
            "resetCardsAvailable": 2,
        },
        "/api/v1/workspaces/ws_1/wallet/balance": {"balanceUsd": 11.73},
    }
    calls = []

    def fake_get(url, *, headers=None, **kwargs):
        path = url.replace(up.OPENDESIGN_API, "")
        calls.append((path, dict(headers or {})))
        return 200, json.dumps(responses[path]).encode()

    monkeypatch.setattr(up, "safe_get", fake_get)
    provider = up._read_opendesign({"QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY": "vela_ctrl_test"}, {})
    assert provider["status"] == "ok"
    assert provider["plan"] == "Plus"
    assert [w["label"] for w in provider["windows"]] == ["5-hour", "Weekly"]
    assert provider["windows"][0]["used_percent"] == 24.0
    assert provider["windows"][1]["used_percent"] == 60.0
    assert provider["balances"][0]["value"] == 11.73
    assert provider["manual_resets"][0]["count"] == 2
    assert all(headers.get("Authorization") == "Bearer vela_ctrl_test" for _, headers in calls)
    assert all(headers.get("x-vela-workspace-id") == "ws_1" for path, headers in calls if "workspaces/ws_1" in path)
    assert "vela_ctrl_test" not in json.dumps(provider)


def test_opendesign_cookie_uses_coding_plan_usage(monkeypatch):
    responses = {
        "/api/v1/workspaces": {"items": [{"workspaceId": "ws_9", "workspaceType": "personal"}]},
        "/api/v1/workspaces/ws_9/billing/coding-plan-usage": {
            "eligible": True,
            "tier": "Go",
            "windows": [{"durationSeconds": 18000, "usedCredits": "500", "limitCredits": "1000", "resetsAt": "2026-12-22T21:00:00Z"}],
        },
        "/api/v1/workspaces/ws_9/wallet/balance": {"balanceUsd": 0},
    }
    seen = []

    def fake_get(url, *, headers=None, **kwargs):
        path = url.replace(up.OPENDESIGN_API, "")
        seen.append(dict(headers or {}))
        return 200, json.dumps(responses[path]).encode()

    monkeypatch.setattr(up, "safe_get", fake_get)
    provider = up._read_opendesign({"QUOTA_SIDEBAR_OPENDESIGN_COOKIE": "session=abc"}, {})
    assert provider["status"] == "ok"
    assert provider["windows"][0]["used_percent"] == 50.0
    assert provider["balances"][0]["value"] == 0.0
    assert all("Authorization" not in h and h.get("Cookie") == "session=abc" for h in seen)


def test_opendesign_rejects_workspace_mismatch(monkeypatch):
    responses = {
        "/api/v1/workspaces": {"items": [{"workspaceId": "ws_1", "isDefault": True}]},
        "/api/v1/workspaces/ws_1/billing/preflight": {
            "workspaceId": "ws_other",
            "codingPlan": {"windows": [{"durationSeconds": 18000, "usedCredits": 1, "limitCredits": 2}]},
        },
        "/api/v1/workspaces/ws_1/wallet/balance": {"balanceUsd": 4.0},
    }

    monkeypatch.setattr(up, "safe_get", lambda url, **kw: (200, json.dumps(responses[url.replace(up.OPENDESIGN_API, "")]).encode()))
    provider = up._read_opendesign({"QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY": "k"}, {})
    assert provider["windows"] == []
    assert provider["balances"][0]["value"] == 4.0


# --------------------------------------------------------------------------- #
# OpenCode
# --------------------------------------------------------------------------- #


def test_opencode_zen_needs_setup_without_cookie():
    provider = up._read_opencode_zen({"OPENCODE_ZEN_API_KEY": "zen-key"}, {})
    assert provider["status"] == "needs_setup"
    assert "cookie" in provider["hint"].lower()


def test_opencode_zen_reads_balance_with_cookie(monkeypatch):
    def fake_get(url, *, headers=None, **kwargs):
        assert (headers or {}).get("Cookie") == "__Host-console_session=abc"
        if url.endswith("/console/api/orgs"):
            return 200, json.dumps({"orgs": [{"id": "org_1"}]}).encode()
        if url.endswith("/console/api/billing/status"):
            assert (headers or {}).get("x-org-id") == "org_1"
            return 200, json.dumps({"balanceMicroCents": "123456789", "mode": "pay-as-you-go"}).encode()
        return 200, json.dumps({"totalCostMicroCents": "100000000"}).encode()

    monkeypatch.setattr(up, "safe_get", fake_get)
    provider = up._read_opencode_zen({"QUOTA_SIDEBAR_OPENCODE_COOKIE": "__Host-console_session=abc"}, {})
    assert provider["status"] == "ok"
    assert provider["balances"][0] == {"label": "Zen balance", "value": 1.2346, "unit": "USD"}
    assert any("Last 30 days spend: $1.00" in note for note in provider["notes"])
    assert any("Free models" in note for note in provider["notes"])


def test_opencode_go_hidden_when_not_configured():
    # No Hermes import available in this unit test: the reader must not raise.
    assert up._read_opencode_go({}, {}) is None


# --------------------------------------------------------------------------- #
# Codex / OpenRouter via the Hermes account-usage facade
# --------------------------------------------------------------------------- #


def _fake_agent_usage(monkeypatch, fetch, credits_view=None):
    agent = types.ModuleType("agent")
    agent.__path__ = []
    account_usage = types.ModuleType("agent.account_usage")
    account_usage.fetch_account_usage = fetch
    account_usage.describe_fetch_error = lambda exc: f"{type(exc).__name__}"
    if credits_view is not None:
        account_usage.build_credits_view = credits_view
    agent.account_usage = account_usage
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.account_usage", account_usage)


def test_codex_reader_uses_snapshot_and_scrubs_raw(monkeypatch):
    snapshot = SimpleNamespace(
        plan="Plus",
        windows=(
            SimpleNamespace(label="Session", used_percent=89.0, reset_at=None, detail=None, scope="account"),
            SimpleNamespace(label="Weekly", used_percent=25.0, reset_at=None, detail=None, scope="account"),
        ),
        details=("You have 1 reset banked - use /usage reset to activate", "Credits balance: $12.34"),
        raw={
            "rate_limit_reset_credits": {"available_count": 1},
            "email": "private@example.com",
            "account_id": "acct_123",
        },
    )
    calls = {}

    def fake_fetch(provider, **kwargs):
        calls["provider"] = provider
        calls["kwargs"] = kwargs
        return snapshot

    _fake_agent_usage(monkeypatch, fake_fetch)
    provider = up._read_codex({}, {})
    assert calls["provider"] == "openai-codex"
    assert calls["kwargs"].get("read_only") is True
    assert provider["status"] == "ok"
    assert provider["plan"] == "Plus"
    assert provider["windows"][0]["label"] == "5-hour"
    assert provider["windows"][1]["label"] == "Weekly"
    assert provider["windows"][0]["used_percent"] == 89.0
    assert provider["manual_resets"][0] == {
        "label": "reset banked",
        "plural": "resets banked",
        "count": 1,
        "hint": "Redeem in Hermes with /usage reset — one credit restores the full session and weekly allowance.",
    }
    assert provider["balances"] == [{"label": "Credits balance", "value": 12.34, "unit": "USD"}]
    text = json.dumps(provider)
    assert "private@example.com" not in text
    assert "acct_123" not in text


def test_codex_reader_hidden_when_signed_out(monkeypatch):
    _fake_agent_usage(monkeypatch, lambda provider, **kwargs: None)
    assert up._read_codex({}, {}) is None


def test_openrouter_reader_parses_balance_and_reset_cadence(monkeypatch):
    snapshot = SimpleNamespace(
        plan=None,
        windows=(SimpleNamespace(label="API key quota", used_percent=0.9, reset_at=None,
                                  detail="$4.96 of $5.00 remaining • resets weekly", scope="account"),),
        details=("Credits balance: $4.58", "API key usage: $0.04 total • $0.04 today"),
        raw=None,
    )
    _fake_agent_usage(monkeypatch, lambda provider, **kwargs: snapshot)
    provider = up._read_openrouter({}, {})
    assert provider["status"] == "ok"
    assert provider["balances"] == [{"label": "Credits balance", "value": 4.58, "unit": "USD"}]
    assert provider["resets"] == [{"label": "Key spend limit", "reset_at": None, "detail": "weekly"}]
    assert provider["windows"][0]["detail"].endswith("resets weekly")


def test_nous_reader_parses_credit_lines(monkeypatch):
    view = SimpleNamespace(
        logged_in=True,
        balance_lines=(
            "📈 Nous credits",
            "Provider: nous (Plus)",
            "Subscription credits: $25.70",
            "Top-up credits: $5.32",
            "Total usable: $31.02",
            "Rollover: $5.77",
            "Renews: 2027-01-20T18:31:48.000Z",
        ),
        failure=None,
        topup_url="https://portal.nousresearch.com/orgs/x/billing?topup=open",
    )
    _fake_agent_usage(monkeypatch, lambda *a, **k: None, credits_view=lambda timeout=10.0: view)
    provider = up._read_nous({}, {})
    assert provider["status"] == "ok"
    assert provider["plan"] == "Plus"
    labels = [b["label"] for b in provider["balances"]]
    assert labels == ["Total usable", "Subscription credits", "Top-up credits", "Rollover"]
    assert provider["resets"][0]["reset_at"] == "2027-01-20T18:31:48Z"
    assert provider["links"][0]["url"].endswith("topup=open")


def test_decorate_puts_nous_total_usable_first_in_cached_snapshot():
    snapshot = {
        "refreshed_at": "2026-12-23T05:00:00Z",
        "refresh_interval": 300,
        "providers": [
            {
                "id": "nous",
                "balances": [
                    {"label": "Subscription credits", "value": 25.4, "unit": "USD"},
                    {"label": "Top-up credits", "value": 5.32, "unit": "USD"},
                    {"label": "Total usable", "value": 30.72, "unit": "USD"},
                ],
            }
        ],
    }
    decorated = up.decorate(snapshot, now=1000.0, refreshing=False, refresh_interval=300)
    labels = [b["label"] for b in decorated["providers"][0]["balances"]]
    assert labels == ["Total usable", "Subscription credits", "Top-up credits"]
    # The caller's snapshot is not mutated.
    assert [b["label"] for b in snapshot["providers"][0]["balances"]][0] == "Subscription credits"


def test_nous_reader_needs_setup_when_referenced_but_signed_out(monkeypatch):
    view = SimpleNamespace(logged_in=False, balance_lines=(), failure=None, topup_url=None)
    _fake_agent_usage(monkeypatch, lambda *a, **k: None, credits_view=lambda timeout=10.0: view)
    provider = up._read_nous({}, {"fallback_providers": [{"provider": "nous"}]})
    assert provider["status"] == "needs_setup"


# --------------------------------------------------------------------------- #
# Configured-provider detection
# --------------------------------------------------------------------------- #


def test_config_provider_tokens_collects_nested_providers():
    config = {
        "model": {"provider": "custom:open-design.ai"},
        "fallback_providers": [{"provider": "venice"}, {"provider": "nous"}],
        "custom_providers": [{"name": "open-design.ai", "base_url": "https://amr-link.open-design.ai/v1"}],
        "auxiliary": {"compression": {"provider": "nous", "fallback_chain": [{"provider": "venice"}]}},
    }
    tokens = up.config_provider_tokens(config)
    assert "custom:open-design.ai" in tokens
    assert "venice" in tokens
    assert "nous" in tokens
    assert "https://amr-link.open-design.ai/v1" in tokens
    assert up._config_mentions(config, ("open-design",)) is True
    assert up._config_mentions(config, ("opencode-go",)) is False

# --------------------------------------------------------------------------- #
# Provider order, renewal events, OpenDesign device sign-in
# --------------------------------------------------------------------------- #


def test_order_providers_moves_listed_ids_first_and_keeps_the_rest():
    providers = [{"id": "a"}, {"id": "b"}, {"id": "c"}, {"id": "d"}]
    assert [p["id"] for p in up.order_providers(providers, ["c", "a"])] == ["c", "a", "b", "d"]
    assert up.order_providers(providers, []) is providers
    assert [p["id"] for p in up.order_providers(providers, ["zzz"])] == ["a", "b", "c", "d"]
    assert [p["id"] for p in up.order_providers(providers, ["B", " b ", "d"])] == ["b", "d", "a", "c"]


def _venice_reading(usd, epoch, events=None):
    provider = up._provider("venice", "Venice AI", "API credits", source="test")
    provider["balances"] = [{"label": "USD balance", "value": usd, "unit": "USD"}]
    provider["resets"] = [{"label": "DIEM epoch", "reset_at": epoch, "detail": "daily"}]
    if events:
        provider["events"] = events
    return provider


def test_annotate_renewals_records_balance_increase_and_epoch_rollover():
    previous = [_venice_reading(5.0, "2026-12-23T00:00:00Z")]
    fresh = [_venice_reading(8.5, "2026-12-24T00:00:00Z")]
    out = up.annotate_renewals(fresh, previous, now=1797972000.0)
    labels = [event["label"] for event in out[0]["events"]]
    assert labels == ["USD balance renewed", "DIEM epoch rolled over"]
    assert out[0]["events"][0]["detail"] == "+$3.50"
    assert out[0]["events"][0]["at"].startswith("2026-12-")


def test_annotate_renewals_ignores_decreases_and_keeps_history():
    previous = [_venice_reading(9.0, "2026-12-23T00:00:00Z")]
    fresh = [_venice_reading(4.0, "2026-12-23T00:00:00Z")]
    up.annotate_renewals(fresh, previous, now=1797972000.0)
    assert "events" not in fresh

    history = [{"label": "USD balance renewed", "detail": "+$1.00", "at": "2026-12-20T00:00:00Z"}]
    previous = [_venice_reading(5.0, "2026-12-23T00:00:00Z", events=history)]
    fresh = [_venice_reading(5.0, "2026-12-23T00:00:00Z")]
    up.annotate_renewals(fresh, previous, now=1797972000.0)
    assert fresh[0]["events"] == history


def test_annotate_renewals_skips_error_readings():
    previous = [_venice_reading(5.0, "2026-12-23T00:00:00Z")]
    failed = up._error_provider("venice", "Venice AI", "API credits", source="test", error="HTTP 503")
    failed["balances"] = [{"label": "USD balance", "value": 50.0, "unit": "USD"}]
    up.annotate_renewals([failed], previous, now=1797972000.0)
    assert "events" not in failed


def test_safe_request_rejects_unsupported_methods():
    with pytest.raises(up.FetchError):
        up.safe_request("DELETE", "https://api.venice.ai/x")
    with pytest.raises(up.FetchError):
        up.safe_request("POST", "http://api.venice.ai/x")


def test_opendesign_device_start_posts_the_cli_authorization(monkeypatch):
    body = json.dumps({
        "deviceId": "dev1",
        "deviceSecret": "secret-1",
        "userCode": "ABCD-1234",
        "activationUrl": "https://open-design.ai/cloud/device?code=ABCD-1234",
        "pollIntervalSeconds": 3,
        "expiresAt": "2026-12-22T21:00:00Z",
    }).encode()
    captured = {}

    def fake(method, url, *, headers=None, json_body=None, **kwargs):
        captured.update(method=method, url=url, body=json_body, headers=dict(headers or {}))
        return 200, body

    monkeypatch.setattr(up, "safe_request", fake)
    started = up.opendesign_device_start(host="test-host")
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/api/v1/cli/device-authorizations")
    assert captured["body"] == {"cliVersion": "0.1.4", "host": "test-host", "profile": "prod"}
    assert captured["headers"]["Origin"] == "https://open-design.ai"
    assert started["device_id"] == "dev1"
    assert started["device_secret"] == "secret-1"
    assert started["user_code"] == "ABCD-1234"
    assert started["interval"] == 3
    assert started["activation_url"].startswith("https://open-design.ai/")


def test_opendesign_device_start_rejects_foreign_activation_url(monkeypatch):
    body = json.dumps({"deviceId": "d", "deviceSecret": "s", "activationUrl": "https://evil.example/x"}).encode()
    monkeypatch.setattr(up, "safe_request", lambda *a, **k: (200, body))
    started = up.opendesign_device_start(host="h")
    assert started["activation_url"] == up.LINK_OPENDESIGN


def test_opendesign_device_start_error_status(monkeypatch):
    monkeypatch.setattr(up, "safe_request", lambda *a, **k: (503, b"{}"))
    with pytest.raises(up.FetchError):
        up.opendesign_device_start(host="h")


def test_opendesign_device_poll_states(monkeypatch):
    responses = [
        (200, json.dumps({"status": "pending"}).encode()),
        (200, json.dumps({"controlKey": "vela_ctrl_abc", "user": {"id": "u"}}).encode()),
        (401, b'{"error":"invalid_device_secret"}'),
        (404, b"{}"),
        (200, json.dumps({"status": "expired"}).encode()),
    ]
    monkeypatch.setattr(up, "safe_request", lambda *a, **k: responses.pop(0))
    assert up.opendesign_device_poll("d1", "s") == ("pending", None)
    assert up.opendesign_device_poll("d1", "s") == ("connected", "vela_ctrl_abc")
    state, detail = up.opendesign_device_poll("d1", "s")
    assert state == "error" and "no longer valid" in detail
    state, detail = up.opendesign_device_poll("d1", "s")
    assert state == "error" and "expired" in detail
    state, detail = up.opendesign_device_poll("d1", "s")
    assert state == "error" and "expired" in detail


def test_od_control_key_reads_nested_metadata():
    assert up._od_control_key({"user": {"metadata": {"control": "vela_ctrl_x"}}}) == "vela_ctrl_x"
    assert up._od_control_key({"user": {"controlKey": "vela_ctrl_y"}}) == "vela_ctrl_y"
    assert up._od_control_key({"runtimeKey": "sk-amr-x"}) is None

def test_next_monthly_rollover_picks_the_next_occurrence():
    from datetime import UTC, datetime

    assert up.next_monthly_rollover(15, datetime(2026, 12, 22, 12, 0, tzinfo=UTC)) == datetime(2027, 1, 15, tzinfo=UTC)
    assert up.next_monthly_rollover(25, datetime(2026, 12, 22, 12, 0, tzinfo=UTC)) == datetime(2026, 12, 25, tzinfo=UTC)
    assert up.next_monthly_rollover(22, datetime(2026, 12, 22, 0, 0, 1, tzinfo=UTC)) == datetime(2027, 1, 22, tzinfo=UTC)
    assert up.next_monthly_rollover(31, datetime(2027, 2, 1, tzinfo=UTC)) == datetime(2027, 2, 28, tzinfo=UTC)
    assert up.next_monthly_rollover(31, datetime(2028, 2, 1, tzinfo=UTC)) == datetime(2028, 2, 29, tzinfo=UTC)
    assert up.next_monthly_rollover(0, datetime(2026, 12, 22, tzinfo=UTC)) is None
    assert up.next_monthly_rollover(32, datetime(2026, 12, 22, tzinfo=UTC)) is None


def test_venice_rollover_day_adds_monthly_renewal(monkeypatch):
    body = json.dumps({
        "data": {
            "accessPermitted": True,
            "apiTier": {"id": "pro"},
            "balances": {"USD": 5.0},
            "nextEpochBegins": "2026-12-23T00:00:00Z",
        }
    }).encode()
    monkeypatch.setattr(up, "safe_get", lambda url, **kw: (200, body))
    provider = up._read_venice({"VENICE_API_KEY": "k"}, {}, {"venice_rollover_day": 15})
    monthly = [r for r in provider["resets"] if r["label"] == "Monthly renewal"]
    assert len(monthly) == 1
    assert monthly[0]["reset_at"].endswith("T00:00:00Z")
    assert monthly[0]["detail"] == "day 15 of each month"
    assert monthly[0]["verb"] == "renews"
    assert monthly[0]["manual"] is True
    assert [r["label"] for r in provider["resets"]] == ["DIEM epoch", "Monthly renewal"]

    plain = up._read_venice({"VENICE_API_KEY": "k"}, {}, {"venice_rollover_day": 0})
    assert [r["label"] for r in plain["resets"]] == ["DIEM epoch"]


def test_opendesign_rollover_day_adds_monthly_renewal(monkeypatch):
    responses = {
        "/api/v1/workspaces": {"items": [{"workspaceId": "ws_1", "isDefault": True}]},
        "/api/v1/workspaces/ws_1/billing/preflight": {
            "codingPlan": {"eligible": True, "tier": "plus", "windows": [
                {"durationSeconds": 604800, "usedCredits": 1, "limitCredits": 10, "resetsAt": "2026-12-25T20:00:00Z"}
            ]},
            "balanceUsd": 7.0,
        },
        "/api/v1/workspaces/ws_1/wallet/balance": {"balanceUsd": 7.0},
    }
    monkeypatch.setattr(up, "safe_get", lambda url, **kw: (200, json.dumps(responses[url.replace(up.OPENDESIGN_API, "")]).encode()))
    provider = up._read_opendesign({"QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY": "k"}, {}, {"opendesign_rollover_day": 3})
    monthly = [r for r in provider["resets"] if r["label"] == "Monthly renewal"]
    assert len(monthly) == 1
    assert monthly[0]["detail"] == "day 3 of each month"
    assert provider["plan"] == "Plus"


def test_annotate_renewals_records_monthly_rollover():
    def monthly(reset_at):
        provider = up._provider("venice", "Venice AI", "API credits", source="test")
        provider["resets"] = [{"label": "Monthly renewal", "reset_at": reset_at}]
        return provider

    now = 1797972000.0  # 2026-12-22
    previous = [monthly("2026-12-15T00:00:00Z")]
    fresh = [monthly("2027-01-15T00:00:00Z")]
    up.annotate_renewals(fresh, previous, now=now)
    assert fresh[0]["events"][0]["label"] == "Monthly rollover"
