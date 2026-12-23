"""Read-only quota and credit readers for the quota-sidebar plugin.

Every figure comes from one of these sources, in order of preference:

* Hermes' public account-usage API (``agent.account_usage.fetch_account_usage``)
  for Codex, OpenRouter, OpenCode Go and Nous — the same calls ``/usage`` makes.
* A provider's own documented API with a key Hermes already stores (Venice
  ``GET /api_keys/rate_limits``).
* The provider's official CLI (``agy usage --json`` for Google One AI /
  Antigravity).
* A control credential the user pasted into the plugin settings (OpenDesign
  control key, OpenCode Console cookie), stored in Hermes' secret scope.

No credential file is read, nothing is scraped from a browser profile, and no
call spends credits, redeems a reset or changes a plan.
"""

from __future__ import annotations

import calendar
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

PLUGIN_ID = "quota-sidebar"
VERSION = "0.8.2"

REFRESH_INTERVAL_S = 300
MIN_REFRESH_INTERVAL_S = 60
FORCE_COOLDOWN_S = 10
CACHE_FILENAME = "quota.json"

# Env names read through agent.secret_scope.get_secret. The two QUOTA_SIDEBAR_*
# names are declared in plugin.yaml config_schema; the others are Hermes' own
# provider key names, reused rather than duplicated.
SECRET_NAMES = (
    "VENICE_API_KEY",
    "OPENCODE_GO_API_KEY",
    "OPENCODE_ZEN_API_KEY",
    "QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY",
    "QUOTA_SIDEBAR_OPENDESIGN_COOKIE",
    "QUOTA_SIDEBAR_OPENCODE_COOKIE",
)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"

VENICE_RATE_LIMITS_URL = "https://api.venice.ai/api/v1/api_keys/rate_limits"
OPENDESIGN_API = "https://amr-api.open-design.ai"
OPENCODE_ORIGIN = "https://opencode.ai"

LINK_CODEX = "https://chatgpt.com/codex/settings/usage"
LINK_GOOGLE_ONE = "https://one.google.com/ai"
LINK_VENICE = "https://venice.ai/settings/api"
LINK_OPENDESIGN = "https://open-design.ai/cloud/dashboard"
LINK_OPENROUTER = "https://openrouter.ai/settings/credits"
LINK_OPENCODE = "https://opencode.ai/console"
LINK_NOUS = "https://portal.nousresearch.com/billing"


class FetchError(RuntimeError):
    """A read failed for a reason that is safe to show (never carries a secret)."""


# --------------------------------------------------------------------------- #
# Safe outbound HTTP
# --------------------------------------------------------------------------- #


def _global_address(host: str, port: int) -> str:
    """Resolve *host* and return one public IP; any non-global answer fails closed."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError(f"could not resolve {host}") from exc
    chosen: str | None = None
    for _family, _type, _proto, _canon, sockaddr in infos:
        try:
            addr = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        except ValueError as exc:
            raise FetchError(f"unexpected address for {host}") from exc
        if addr.version == 6 and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if not addr.is_global:
            raise FetchError(f"{host} resolved to a non-public address")
        if chosen is None:
            chosen = str(addr)
    if chosen is None:
        raise FetchError(f"no address for {host}")
    return chosen


def safe_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    json_body: Mapping | None = None,
    timeout: float = 12.0,
    max_bytes: int = 1_048_576,
) -> tuple[int, bytes]:
    """HTTPS request pinned to a vetted public address, no redirects, bounded body.

    The connection goes to the resolved IP while SNI and the Host header carry
    the real hostname, so certificate verification still checks the hostname
    and a second DNS lookup cannot redirect the request to a private address.
    """
    verb = str(method or "GET").upper()
    if verb not in ("GET", "POST"):
        raise FetchError("only GET and POST are allowed")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise FetchError("only https URLs are allowed")
    if parts.username or parts.password:
        raise FetchError("URL credentials are not allowed")
    host = parts.hostname
    if not host:
        raise FetchError("URL has no host")
    port = parts.port or 443
    ip = _global_address(host, port)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    request_headers = {"Host": host if port == 443 else f"{host}:{port}", "Accept": "application/json"}
    for key, value in (headers or {}).items():
        request_headers[key] = value
    if json_body is not None:
        request_headers["Content-Type"] = "application/json"

    import httpx

    ip_host = f"[{ip}]" if ":" in ip else ip
    with httpx.Client(verify=True, follow_redirects=False, trust_env=False, timeout=timeout) as client:
        with client.stream(
            verb,
            f"https://{ip_host}:{port}{path}",
            headers=request_headers,
            json=json_body,
            extensions={"sni_hostname": host},
        ) as response:
            status = response.status_code
            if 300 <= status < 400:
                raise FetchError(f"redirect refused (HTTP {status})")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise FetchError("response too large")
            return status, bytes(body)


def safe_get(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 12.0,
    max_bytes: int = 1_048_576,
) -> tuple[int, bytes]:
    """HTTPS GET through the pinned-address guard."""
    return safe_request("GET", url, headers=headers, timeout=timeout, max_bytes=max_bytes)


def _json_object(body: bytes) -> dict:
    try:
        value = json.loads(body.decode("utf-8", "replace"))
    except ValueError as exc:
        raise FetchError("response was not JSON") from exc
    if not isinstance(value, dict):
        raise FetchError("response was not a JSON object")
    return value


# --------------------------------------------------------------------------- #
# Small value helpers
# --------------------------------------------------------------------------- #


def _now_iso() -> str:
    return _iso(datetime.now(UTC))


def _iso(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if isinstance(value, (int, float)):
        try:
            return _iso(datetime.fromtimestamp(float(value), UTC))
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.year <= 1970:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return _iso(dt)


def _parse_iso(text: object) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def next_monthly_rollover(day: int, now: datetime) -> datetime | None:
    """Next 00:00 UTC on *day* of the month (clamped to the month's last day)."""
    if not isinstance(day, int) or not 1 <= day <= 31:
        return None
    moment = now if now.tzinfo else now.replace(tzinfo=UTC)

    def at(year: int, month: int) -> datetime:
        last = calendar.monthrange(year, month)[1]
        return datetime(year, month, min(day, last), 0, 0, tzinfo=UTC)

    candidate = at(moment.year, moment.month)
    if candidate <= moment:
        year, month = (moment.year + 1, 1) if moment.month == 12 else (moment.year, moment.month + 1)
        candidate = at(year, month)
    return candidate


def _rollover_reset(options: Mapping | None, key: str) -> dict | None:
    """A user-declared monthly renewal day, shown as a reset row."""
    day = _int((options or {}).get(key))
    if day is None or not 1 <= day <= 31:
        return None
    nxt = next_monthly_rollover(day, datetime.now(UTC))
    if nxt is None:
        return None
    return {
        "label": "Monthly renewal",
        "reset_at": _iso(nxt),
        "detail": f"day {day} of each month",
        "verb": "renews",
        "past": "renewed",
        "manual": True,
    }


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _int(value: object) -> int | None:
    number = _num(value)
    return int(number) if number is not None else None


def _window(
    label: str,
    used_percent: object = None,
    reset_at: object = None,
    detail: object = None,
    *,
    scope: str = "account",
) -> dict:
    out: dict = {"label": str(label)[:80], "scope": scope}
    used = _num(used_percent)
    if used is not None:
        clamped = max(0.0, min(100.0, used))
        out["used_percent"] = round(clamped, 1)
        out["remaining_percent"] = round(100.0 - clamped, 1)
    reset = _iso(reset_at)
    if reset:
        out["reset_at"] = reset
    if detail:
        out["detail"] = str(detail)[:240]
    return out


def _balance(label: str, value: object, unit: str = "USD") -> dict | None:
    number = _num(value)
    if number is None:
        return None
    return {"label": label, "value": round(number, 4), "unit": unit}


def _provider(pid: str, name: str, subtitle: str, *, source: str) -> dict:
    return {
        "id": pid,
        "name": name,
        "subtitle": subtitle,
        "source": source,
        "status": "ok",
        "plan": None,
        "windows": [],
        "balances": [],
        "resets": [],
        "notes": [],
        "manual_resets": [],
        "links": [],
        "error": None,
        "hint": None,
        "observed_at": _now_iso(),
        "stale": False,
    }


def _describe_error(exc: BaseException) -> str:
    """Short, non-secret cause. Uses Hermes' own scrubbing helper when present."""
    if isinstance(exc, FetchError):
        return str(exc)[:200]
    try:
        from agent.account_usage import describe_fetch_error

        return describe_fetch_error(exc)[:200]
    except Exception:
        return type(exc).__name__


def _not_configured(exc: BaseException) -> bool:
    """True when the exception means "this provider has no usable sign-in"."""
    name = type(exc).__name__
    if isinstance(exc, ImportError):
        return True
    if name in {"ProviderNotSignedIn", "NoCodexUsageCredential", "UsageCredentialUnavailable"}:
        return True
    text = str(exc).lower()
    return "no usable credentials" in text or "not signed in" in text or "no credentials" in text


def _error_provider(pid: str, name: str, subtitle: str, *, source: str, error: str, hint: str | None = None) -> dict:
    provider = _provider(pid, name, subtitle, source=source)
    provider["status"] = "error"
    provider["error"] = error
    provider["hint"] = hint or "Open the provider page to check the account, or refresh after fixing the credential."
    return provider


def _needs_setup(pid: str, name: str, subtitle: str, *, source: str, hint: str, link: str | None = None, link_label: str = "Open console") -> dict:
    provider = _provider(pid, name, subtitle, source=source)
    provider["status"] = "needs_setup"
    provider["hint"] = hint
    if link:
        provider["links"].append({"label": link_label, "url": link})
    return provider


# --------------------------------------------------------------------------- #
# Config helpers ("configured in the main config")
# --------------------------------------------------------------------------- #


def config_provider_tokens(config: Mapping | None) -> set[str]:
    """Lower-case provider ids / custom-provider names and URLs the config mentions."""
    tokens: set[str] = set()
    if not isinstance(config, Mapping):
        return tokens

    def add(value: object) -> None:
        if isinstance(value, str) and value.strip():
            tokens.add(value.strip().lower())

    def add_model_entry(entry: object) -> None:
        if not isinstance(entry, Mapping):
            return
        add(entry.get("provider"))
        add(entry.get("base_url"))
        for item in entry.get("fallback_chain") or []:
            add_model_entry(item)

    add_model_entry(config.get("model"))
    for item in config.get("fallback_providers") or []:
        add_model_entry(item)
    for item in config.get("custom_providers") or []:
        if isinstance(item, Mapping):
            add(item.get("name"))
            add(item.get("base_url"))
    for item in (config.get("auxiliary") or {}).values():
        add_model_entry(item)
    return tokens


def _config_mentions(config: Mapping | None, needles: tuple[str, ...]) -> bool:
    for token in config_provider_tokens(config):
        for needle in needles:
            if needle in token:
                return True
    return False


# --------------------------------------------------------------------------- #
# Providers
# --------------------------------------------------------------------------- #


def _read_codex(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    errs: list[BaseException] = []
    try:
        from agent.account_usage import fetch_account_usage

        snap = fetch_account_usage("openai-codex", read_only=True, on_error=errs.append)
    except Exception as exc:
        if _not_configured(exc):
            return None
        return _error_provider(
            "openai-codex", "ChatGPT · Codex", "Codex subscription",
            source="Hermes account usage", error=_describe_error(exc),
        )
    if snap is None:
        if not errs or all(_not_configured(e) for e in errs):
            return None
        return _error_provider(
            "openai-codex", "ChatGPT · Codex", "Codex subscription",
            source="Hermes account usage", error=_describe_error(errs[0]),
        )

    provider = _provider("openai-codex", "ChatGPT · Codex", "Codex subscription", source="Hermes account usage")
    provider["plan"] = snap.plan
    for window in snap.windows:
        # Hermes calls the rolling window "Session"; the Codex UI calls it the 5-hour limit.
        label = "5-hour" if str(window.label).strip().lower() == "session" else window.label
        provider["windows"].append(_window(
            label, window.used_percent, window.reset_at, window.detail,
            scope=getattr(window, "scope", "account") or "account",
        ))
    for line in snap.details:
        text = str(line).strip()
        if not text:
            continue
        match = re.match(r"^Credits balance:\s*\$([0-9][0-9,]*\.?[0-9]*)$", text)
        if match:
            balance = _balance("Credits balance", match.group(1).replace(",", ""))
            if balance:
                provider["balances"].append(balance)
            continue
        if "reset" in text.lower() and "banked" in text.lower():
            continue  # shown from rate_limit_reset_credits below
        provider["notes"].append(text[:240])

    raw = snap.raw if isinstance(getattr(snap, "raw", None), dict) else {}
    count = _int((raw.get("rate_limit_reset_credits") or {}).get("available_count"))
    if count is not None and count > 0:
        provider["manual_resets"].append({
            "label": "reset banked",
            "plural": "resets banked",
            "count": count,
            "hint": "Redeem in Hermes with /usage reset — one credit restores the full session and weekly allowance.",
        })
    provider["links"].append({"label": "Open usage page", "url": LINK_CODEX})
    return provider


def _read_openrouter(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    errs: list[BaseException] = []
    try:
        from agent.account_usage import fetch_account_usage

        snap = fetch_account_usage("openrouter", on_error=errs.append)
    except Exception as exc:
        if _not_configured(exc):
            return None
        return _error_provider(
            "openrouter", "OpenRouter", "API credits", source="Hermes account usage",
            error=_describe_error(exc),
        )
    if snap is None:
        if not errs or all(_not_configured(e) for e in errs):
            return None
        return _error_provider(
            "openrouter", "OpenRouter", "API credits", source="Hermes account usage",
            error=_describe_error(errs[0]),
        )

    provider = _provider("openrouter", "OpenRouter", "API credits", source="Hermes account usage")
    for window in snap.windows:
        provider["windows"].append(_window(window.label, window.used_percent, window.reset_at, window.detail))
    for line in snap.details:
        text = str(line).strip()
        if not text:
            continue
        match = re.match(r"^Credits balance:\s*\$([0-9][0-9,]*\.?[0-9]*)$", text)
        if match:
            balance = _balance("Credits balance", match.group(1).replace(",", ""))
            if balance:
                provider["balances"].append(balance)
            continue
        provider["notes"].append(text[:240])
    # The key's spend limit resets on a cadence the API names only in words.
    for window in snap.windows:
        detail = window.detail or ""
        match = re.search(r"resets\s+(daily|weekly|monthly)", detail, re.IGNORECASE)
        if match:
            provider["resets"].append({"label": "Key spend limit", "reset_at": None, "detail": match.group(1).lower()})
    provider["links"].append({"label": "Open credits page", "url": LINK_OPENROUTER})
    return provider


def _read_venice(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    key = (secrets.get("VENICE_API_KEY") or "").strip()
    if not key:
        return None
    try:
        status, body = safe_get(VENICE_RATE_LIMITS_URL, headers={"Authorization": f"Bearer {key}"})
    except FetchError as exc:
        return _error_provider("venice", "Venice AI", "API credits", source="Venice API", error=str(exc))
    if status in (401, 403):
        return _error_provider(
            "venice", "Venice AI", "API credits", source="Venice API",
            error=f"Venice rejected the API key (HTTP {status}).",
            hint="Check VENICE_API_KEY in Hermes (hermes config / .env) or recreate the key at venice.ai/settings/api.",
        )
    if status != 200:
        return _error_provider(
            "venice", "Venice AI", "API credits", source="Venice API",
            error=f"Venice answered HTTP {status}.",
        )
    try:
        data = _json_object(body).get("data") or {}
    except FetchError as exc:
        return _error_provider("venice", "Venice AI", "API credits", source="Venice API", error=str(exc))
    if not isinstance(data, dict):
        return _error_provider("venice", "Venice AI", "API credits", source="Venice API", error="unexpected response shape")

    provider = _provider("venice", "Venice AI", "API credits", source="Venice API")
    tier = (data.get("apiTier") or {}).get("id") if isinstance(data.get("apiTier"), dict) else None
    provider["plan"] = str(tier).title() if tier else None

    balances = data.get("balances") or {}
    if isinstance(balances, dict):
        usd = _balance("USD balance", balances.get("USD"))
        if usd:
            provider["balances"].append(usd)
        diem = _num(balances.get("DIEM"))
        if diem:
            provider["balances"].append({"label": "DIEM", "value": round(diem, 4), "unit": "DIEM"})
        bundled = _num(balances.get("BUNDLED_CREDITS"))
        if bundled:
            provider["balances"].append({"label": "Bundled credits", "value": round(bundled, 4), "unit": "credits"})

    if data.get("accessPermitted") is False:
        provider["notes"].append("Key is not permitted to spend right now.")
    next_epoch = _iso(data.get("nextEpochBegins"))
    if next_epoch:
        provider["resets"].append({"label": "DIEM epoch", "reset_at": next_epoch, "detail": "daily"})
    rollover = _rollover_reset(options, "venice_rollover_day")
    if rollover:
        provider["resets"].append(rollover)
    expires = _iso(data.get("keyExpiration"))
    if expires:
        provider["notes"].append(f"API key expires {expires}")
    provider["links"].append({"label": "Open API settings", "url": LINK_VENICE})
    return provider


_AGY_ENV_PASSTHROUGH = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")


def _agy_env(marker: str) -> dict[str, str]:
    """Explicit minimal environment for `agy` — never the whole process env."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "AGY_USAGE_PROBE": marker,
    }
    for name in _AGY_ENV_PASSTHROUGH:
        value = os.environ.get(name)
        if value:
            env[name] = value
    if "HOME" not in env:
        env["HOME"] = str(Path.home())
    return env


def _kill_marked_processes(marker: str) -> None:
    """Kill any process that inherited the probe marker (a CLI may detach a child)."""
    try:
        entries = os.listdir("/proc")
    except OSError:
        return
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        if f"AGY_USAGE_PROBE={marker}".encode() in raw:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def run_agy_usage(exe: str, *, timeout: float = 20.0) -> dict:
    """Run the official `agy usage --json` read-only command and return its payload."""
    marker = f"quota-sidebar-{os.getpid()}-{time.monotonic_ns()}"
    proc = subprocess.Popen(
        [exe, "usage", "--json"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env=_agy_env(marker),
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise FetchError("agy usage timed out") from None
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        _kill_marked_processes(marker)
    if proc.returncode != 0:
        raise FetchError(f"agy usage exited with code {proc.returncode}")
    if len(stdout) > 524_288:
        raise FetchError("agy usage output too large")
    try:
        payload = json.loads(stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise FetchError("agy usage did not print JSON") from exc
    if not isinstance(payload, dict):
        raise FetchError("agy usage output was not a JSON object")
    return payload


def _read_antigravity(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    exe = shutil.which("agy")
    if not exe:
        return None
    try:
        payload = run_agy_usage(exe)
    except (FetchError, OSError) as exc:
        return _error_provider(
            "google-antigravity", "Google One AI", "Antigravity", source="agy usage --json",
            error=_describe_error(exc),
            hint="Run `agy login` if the CLI is signed out, or `agy usage` to check it in a terminal.",
        )
    status = str(payload.get("status") or "")
    if status != "SUCCESS":
        return _error_provider(
            "google-antigravity", "Google One AI", "Antigravity", source="agy usage --json",
            error=f"agy usage reported {status or 'an error'}.",
            hint="Run `agy login` if the CLI is signed out.",
        )
    data = ((payload.get("command") or {}).get("data") or {}) if isinstance(payload.get("command"), dict) else {}
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return _error_provider(
            "google-antigravity", "Google One AI", "Antigravity", source="agy usage --json",
            error="unexpected agy usage payload",
        )

    provider = _provider("google-antigravity", "Google One AI", "Antigravity", source="agy usage --json")
    window_names = {"5h": "5-hour", "weekly": "Weekly"}
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name") or "Quota")[:60]
        five_hour: list[dict] = []
        weekly: list[dict] = []
        other: list[dict] = []
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            fraction = _num(bucket.get("remaining_fraction"))
            if fraction is None:
                continue
            used = (1.0 - max(0.0, min(1.0, fraction))) * 100.0
            kind = str(bucket.get("window") or "")
            label = f"{group_name} · {window_names.get(kind, kind or 'Limit')}"
            window = _window(label, used, bucket.get("reset_time"))
            if kind == "5h":
                five_hour.append(window)
            elif kind == "weekly":
                weekly.append(window)
            else:
                other.append(window)
        # Each model group stays together: its 5-hour meter above its weekly meter.
        provider["windows"].extend(five_hour + weekly + other)
    if not provider["windows"]:
        provider["notes"].append("agy usage returned no quota windows.")
    provider["links"].append({"label": "Open Google One AI", "url": LINK_GOOGLE_ONE})
    return provider


def _find_int(payload: object, keys: tuple[str, ...]) -> int | None:
    """Breadth-first search for the first integer under one of *keys*."""
    queue: list = [payload]
    while queue:
        node = queue.pop(0)
        if isinstance(node, dict):
            for key in keys:
                if key in node:
                    value = _int(node[key])
                    if value is not None:
                        return value
            queue.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            queue.extend(v for v in node if isinstance(v, (dict, list)))
    return None


def _od_headers(credential: str, *, cookie: bool, workspace_id: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "Origin": "https://open-design.ai",
        "Referer": "https://open-design.ai/cloud/dashboard",
    }
    if cookie:
        headers["Cookie"] = credential
    else:
        headers["Authorization"] = f"Bearer {credential}"
    if workspace_id:
        headers["x-vela-workspace-id"] = workspace_id
    return headers


def _od_pick_workspace(body: dict) -> tuple[str | None, str | None]:
    items = body.get("items") if isinstance(body.get("items"), list) else []
    if not items and body.get("workspaceId"):
        return str(body["workspaceId"]), body.get("tier")
    personal = [w for w in items if isinstance(w, dict) and str(w.get("workspaceType") or "").lower() in ("", "personal")]
    pool = personal or [w for w in items if isinstance(w, dict)]
    chosen = next((w for w in pool if w.get("isDefault")), None) or (pool[0] if pool else None)
    if not chosen:
        return None, None
    return (str(chosen.get("workspaceId")) if chosen.get("workspaceId") else None), None


def _od_windows(payload: dict) -> tuple[list[dict], str | None, bool | None]:
    """Extract Coding Plan windows, tier and eligibility from a preflight/usage body."""
    plan_obj = payload.get("codingPlan") if isinstance(payload.get("codingPlan"), dict) else payload
    windows_out: list[dict] = []
    labels = {18000: "5-hour", 86400: "Daily", 604800: "Weekly", 2592000: "Monthly"}
    for item in plan_obj.get("windows") or []:
        if not isinstance(item, dict):
            continue
        duration = _int(item.get("durationSeconds"))
        label = labels.get(duration or -1)
        if not label:
            continue
        limit = _num(item.get("limitCredits"))
        used = _num(item.get("usedCredits"))
        if used is None and limit is not None:
            remaining = _num(item.get("remainingCredits"))
            used = limit - remaining if remaining is not None else None
        if used is None or not limit or limit <= 0:
            continue
        windows_out.append(_window(label, used / limit * 100.0, item.get("resetsAt")))
    tier = plan_obj.get("tier") or payload.get("tier")
    eligible = plan_obj.get("eligible")
    return windows_out, (str(tier).title() if tier else None), (eligible if isinstance(eligible, bool) else None)


def _read_opendesign(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    control_key = (secrets.get("QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY") or "").strip()
    cookie = (secrets.get("QUOTA_SIDEBAR_OPENDESIGN_COOKIE") or "").strip()
    configured = _config_mentions(config, ("open-design", "open_design")) or bool(control_key or cookie)
    if not configured:
        return None
    if not control_key and not cookie:
        return _needs_setup(
            "open-design", "OpenDesign", "Coding Plan & wallet", source="OpenDesign billing API",
            hint=(
                "The sk-amr API key cannot read plan quota. Paste an OpenDesign control key "
                "(from the desktop app sign-in or the vela login command) in Settings → Plugins → Hermes Quota Sidebar."
            ),
            link=LINK_OPENDESIGN, link_label="Open cloud dashboard",
        )

    use_cookie = not control_key
    credential = cookie if use_cookie else control_key
    try:
        status, body = safe_get(f"{OPENDESIGN_API}/api/v1/workspaces", headers=_od_headers(credential, cookie=use_cookie))
        if status in (401, 403):
            return _error_provider(
                "open-design", "OpenDesign", "Coding Plan & wallet", source="OpenDesign billing API",
                error=f"OpenDesign rejected the {'console cookie' if use_cookie else 'control key'} (HTTP {status}).",
                hint="Paste a fresh control key or console cookie in Settings → Plugins → Hermes Quota Sidebar.",
            )
        if status != 200:
            return _error_provider(
                "open-design", "OpenDesign", "Coding Plan & wallet", source="OpenDesign billing API",
                error=f"OpenDesign answered HTTP {status}.",
            )
        workspace_id, _ = _od_pick_workspace(_json_object(body))
        if not workspace_id:
            return _error_provider(
                "open-design", "OpenDesign", "Coding Plan & wallet", source="OpenDesign billing API",
                error="no workspace found for this credential",
            )
    except FetchError as exc:
        return _error_provider("open-design", "OpenDesign", "Coding Plan & wallet", source="OpenDesign billing API", error=str(exc))

    provider = _provider("open-design", "OpenDesign", "Coding Plan & wallet", source="OpenDesign billing API")
    errors: list[str] = []

    # Plan windows: preflight (control key) or coding-plan-usage (console cookie).
    usage_path = (
        f"/api/v1/workspaces/{workspace_id}/billing/coding-plan-usage"
        if use_cookie
        else f"/api/v1/workspaces/{workspace_id}/billing/preflight"
    )
    try:
        status, body = safe_get(f"{OPENDESIGN_API}{usage_path}", headers=_od_headers(credential, cookie=use_cookie, workspace_id=workspace_id))
        if status == 200:
            payload = _json_object(body)
            returned = payload.get("workspaceId")
            if returned and str(returned) != workspace_id:
                errors.append("workspace mismatch in quota response")
            else:
                windows, tier, eligible = _od_windows(payload)
                provider["windows"] = windows
                if tier:
                    provider["plan"] = tier
                if eligible is False:
                    provider["notes"].append("No active Coding Plan subscription for this workspace.")
                elif not windows:
                    provider["notes"].append("OpenDesign returned no Coding Plan windows.")
                balance = _num(payload.get("balanceUsd"))
                if balance is not None:
                    provider["balances"].append({"label": "Wallet balance", "value": round(balance, 4), "unit": "USD"})
                count = _find_int(payload, ("resetCardsAvailable", "availableResetCards", "resetCardCount", "resetCards"))
                if count is not None and count > 0:
                    provider["manual_resets"].append({
                        "label": "reset card",
                        "plural": "reset cards",
                        "count": count,
                        "hint": "A Reset Card refreshes the Coding Plan window from the OpenDesign console.",
                    })
        elif status in (401, 403):
            errors.append(f"quota read refused (HTTP {status})")
        else:
            errors.append(f"quota read answered HTTP {status}")
    except FetchError as exc:
        errors.append(str(exc))

    # Wallet balance is an independent read; keep it even when the plan read failed.
    try:
        status, body = safe_get(
            f"{OPENDESIGN_API}/api/v1/workspaces/{workspace_id}/wallet/balance",
            headers=_od_headers(credential, cookie=use_cookie, workspace_id=workspace_id),
        )
        if status == 200:
            payload = _json_object(body)
            balance = _num(payload.get("balanceUsd"))
            if balance is not None and not any(b["label"] == "Wallet balance" for b in provider["balances"]):
                provider["balances"].append({"label": "Wallet balance", "value": round(balance, 4), "unit": "USD"})
        elif status in (401, 403):
            errors.append(f"wallet read refused (HTTP {status})")
    except FetchError as exc:
        errors.append(str(exc))

    if errors and not provider["windows"] and not provider["balances"]:
        provider["status"] = "error"
        provider["error"] = errors[0]
        provider["hint"] = "Paste a fresh OpenDesign control key or console cookie in Settings → Plugins → Hermes Quota Sidebar."
    elif errors:
        provider["notes"].append("Partial read: " + "; ".join(errors[:2]))
    rollover = _rollover_reset(options, "opendesign_rollover_day")
    if rollover:
        provider["resets"].append(rollover)
    provider["links"].append({"label": "Open cloud dashboard", "url": LINK_OPENDESIGN})
    return provider


OPENDESIGN_CLI_VERSION = "0.1.4"
OPENDESIGN_DEVICE_START = f"{OPENDESIGN_API}/api/v1/cli/device-authorizations"
OPENDESIGN_DEVICE_TOKEN = f"{OPENDESIGN_API}/api/v1/cli/device-authorizations/{{device_id}}/token"


def _opendesign_url_ok(url: object) -> bool:
    if not isinstance(url, str) or not url:
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "open-design.ai" or host.endswith(".open-design.ai"))


def _od_device_headers() -> dict[str, str]:
    return {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "Origin": "https://open-design.ai",
        "Referer": "https://open-design.ai/cloud/dashboard",
    }


def opendesign_device_start(host: str | None = None) -> dict:
    """Start the official device-code sign-in (the flow `vela login` runs).

    Returns the public half of the authorization plus the device secret, which
    the caller keeps server-side and never forwards to the renderer.
    """
    name = (host or socket.gethostname() or "").strip()
    if not name:
        raise FetchError("could not read this computer's hostname for the OpenDesign sign-in")
    status, body = safe_request(
        "POST",
        OPENDESIGN_DEVICE_START,
        headers=_od_device_headers(),
        json_body={"cliVersion": OPENDESIGN_CLI_VERSION, "host": name[:120], "profile": "prod"},
    )
    payload = _json_object(body) if body.strip() else {}
    if status not in (200, 201):
        raise FetchError(f"OpenDesign sign-in answered HTTP {status}")
    device_id = str(payload.get("deviceId") or "").strip()
    secret = str(payload.get("deviceSecret") or "").strip()
    if not device_id or not secret:
        raise FetchError("OpenDesign sign-in returned no device authorization")
    interval = _num(payload.get("pollIntervalSeconds"))
    raw_exp = payload.get("expiresAt")
    expires_ts = _parse_iso(raw_exp)
    if expires_ts is None:
        number = _num(raw_exp)
        if number and number > 1e11:
            expires_ts = number / 1000.0
        elif number and number > 1e9:
            expires_ts = number
    expires_ts = expires_ts or (time.time() + 600)
    activation = payload.get("activationUrl")
    if not _opendesign_url_ok(activation):
        activation = LINK_OPENDESIGN
    return {
        "device_id": device_id,
        "device_secret": secret,
        "user_code": str(payload.get("userCode") or "").strip()[:32],
        "activation_url": str(activation),
        "interval": int(max(2, min(10, interval or 2))),
        "expires_at": _iso(datetime.fromtimestamp(expires_ts, UTC)),
        "expires_ts": expires_ts,
    }


def _od_control_key(payload: dict) -> str | None:
    """Find the control key in a device-token response (top level or under user/metadata)."""
    candidates: list = [payload.get("controlKey"), payload.get("control")]
    user = payload.get("user")
    if isinstance(user, dict):
        candidates.extend([user.get("controlKey"), user.get("control")])
        metadata = user.get("metadata")
        if isinstance(metadata, dict):
            candidates.extend([metadata.get("control"), metadata.get("controlKey")])
    for value in candidates:
        text = str(value or "").strip()
        if text.startswith("vela_ctrl_"):
            return text
    return None


def opendesign_device_poll(device_id: str, device_secret: str) -> tuple[str, str | None]:
    """Poll one step of the device sign-in: ("pending"|"connected"|"error", detail)."""
    url = OPENDESIGN_DEVICE_TOKEN.format(device_id=quote(str(device_id), safe=""))
    status, body = safe_request(
        "POST",
        url,
        headers=_od_device_headers(),
        json_body={"deviceSecret": device_secret},
    )
    try:
        payload = json.loads(body.decode("utf-8", "replace")) if body.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if status == 200:
        key = _od_control_key(payload)
        if key:
            return "connected", key
        state = str(payload.get("status") or "").lower()
        if state in ("expired", "canceled", "cancelled", "denied", "rejected"):
            return "error", f"the sign-in request was {state} — start again"
        return "pending", None
    if status == 404:
        return "error", "the sign-in request expired — start again"
    if status == 401:
        return "error", "the sign-in code is no longer valid — start again"
    return "error", f"OpenDesign sign-in answered HTTP {status}"


def _read_opencode_go(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    errs: list[BaseException] = []
    try:
        from agent.account_usage import fetch_account_usage

        snap = fetch_account_usage("opencode-go", on_error=errs.append)
    except Exception as exc:
        if _not_configured(exc):
            snap = None
            errs = [exc]
        else:
            return _error_provider(
                "opencode-go", "OpenCode Go", "Subscription", source="Hermes account usage",
                error=_describe_error(exc),
            )
    if snap is None:
        mentioned = _config_mentions(config, ("opencode-go", "opencode_go"))
        if errs and not all(_not_configured(e) for e in errs):
            return _error_provider(
                "opencode-go", "OpenCode Go", "Subscription", source="Hermes account usage",
                error=_describe_error(errs[0]),
            )
        if mentioned and not secrets.get("OPENCODE_GO_API_KEY"):
            return _needs_setup(
                "opencode-go", "OpenCode Go", "Subscription", source="Hermes account usage",
                hint="OpenCode Go is referenced in the config but OPENCODE_GO_API_KEY is not set.",
                link=LINK_OPENCODE, link_label="Open OpenCode console",
            )
        return None

    provider = _provider("opencode-go", "OpenCode Go", "Subscription", source="Hermes account usage")
    for window in snap.windows:
        provider["windows"].append(_window(window.label, window.used_percent, window.reset_at, window.detail))
    if not provider["windows"]:
        provider["notes"].append("OpenCode Go returned no usage windows.")
    provider["links"].append({"label": "Open OpenCode console", "url": LINK_OPENCODE})
    return provider


def _pick_org(body: object) -> str | None:
    items: list = []
    if isinstance(body, list):
        items = body
    elif isinstance(body, dict):
        for key in ("orgs", "items", "workspaces", "data"):
            value = body.get(key)
            if isinstance(value, list):
                items = value
                break
            if isinstance(value, dict) and isinstance(value.get("items"), list):
                items = value["items"]
                break
    for item in items:
        if isinstance(item, dict):
            for key in ("id", "orgId", "workspaceId"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


def _read_opencode_zen(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    cookie = (secrets.get("QUOTA_SIDEBAR_OPENCODE_COOKIE") or "").strip()
    configured = bool(
        cookie
        or secrets.get("OPENCODE_ZEN_API_KEY")
        or _config_mentions(config, ("opencode-zen", "opencode_zen"))
    )
    if not configured:
        return None
    if not cookie:
        return _needs_setup(
            "opencode-zen", "OpenCode Zen", "Credits & free models", source="OpenCode console",
            hint=(
                "Zen balance is shown only in the OpenCode console; API keys cannot read it. "
                "Paste your console cookie in Settings → Plugins → Hermes Quota Sidebar. "
                "Free models have per-model rate limits and no account quota."
            ),
            link=LINK_OPENCODE, link_label="Open OpenCode console",
        )

    provider = _provider("opencode-zen", "OpenCode Zen", "Credits & free models", source="OpenCode console")
    headers = {"Cookie": cookie, "User-Agent": USER_AGENT, "Accept": "application/json", "Origin": OPENCODE_ORIGIN, "Referer": f"{OPENCODE_ORIGIN}/console"}
    try:
        status, body = safe_get(f"{OPENCODE_ORIGIN}/console/api/orgs", headers=headers)
        if status in (401, 403):
            return _error_provider(
                "opencode-zen", "OpenCode Zen", "Credits & free models", source="OpenCode console",
                error=f"OpenCode console rejected the cookie (HTTP {status}).",
                hint="Sign in at opencode.ai and paste a fresh console cookie in plugin settings.",
            )
        if status != 200:
            return _error_provider(
                "opencode-zen", "OpenCode Zen", "Credits & free models", source="OpenCode console",
                error=f"OpenCode console answered HTTP {status}.",
            )
        org_id = _pick_org(json.loads(body.decode("utf-8", "replace")))
    except (FetchError, ValueError) as exc:
        return _error_provider("opencode-zen", "OpenCode Zen", "Credits & free models", source="OpenCode console", error=str(exc) or "unexpected response")
    if not org_id:
        return _error_provider(
            "opencode-zen", "OpenCode Zen", "Credits & free models", source="OpenCode console",
            error="no OpenCode workspace found for this cookie",
        )

    headers = {**headers, "x-org-id": org_id}
    try:
        status, body = safe_get(f"{OPENCODE_ORIGIN}/console/api/billing/status", headers=headers)
        if status == 200:
            payload = _json_object(body)
            micro = _int(payload.get("balanceMicroCents"))
            if micro is None:
                micro = _find_int(payload, ("balanceMicroCents",))
            if micro is not None:
                provider["balances"].append({"label": "Zen balance", "value": round(micro / 1e8, 4), "unit": "USD"})
            available = _int(payload.get("availableMicroCents"))
            if available is not None and available != micro:
                provider["balances"].append({"label": "Available credit", "value": round(available / 1e8, 4), "unit": "USD"})
            mode = payload.get("mode")
            if isinstance(mode, str) and mode:
                provider["notes"].append(f"Billing mode: {mode.replace('-', ' ')}")
            if micro is None:
                provider["notes"].append("OpenCode returned no Zen balance for this workspace.")
        elif status in (401, 403):
            provider["status"] = "error"
            provider["error"] = f"OpenCode billing read refused (HTTP {status})."
            provider["hint"] = "Paste a fresh console cookie in plugin settings."
        else:
            provider["notes"].append(f"Billing status answered HTTP {status}.")
    except (FetchError, ValueError) as exc:
        provider["status"] = "error"
        provider["error"] = str(exc) or "unexpected billing response"
        provider["hint"] = "Paste a fresh console cookie in plugin settings."

    try:
        status, body = safe_get(f"{OPENCODE_ORIGIN}/console/api/usage/summary?range=30d", headers=headers)
        if status == 200:
            payload = _json_object(body)
            micro = _int(payload.get("totalCostMicroCents"))
            if micro is None:
                micro = _find_int(payload, ("totalCostMicroCents",))
            if micro is not None:
                provider["notes"].append(f"Last 30 days spend: ${micro / 1e8:.2f}")
    except (FetchError, ValueError):
        pass  # optional detail

    provider["notes"].append("Free models: no account quota; rate limits are per model.")
    provider["links"].append({"label": "Open OpenCode console", "url": LINK_OPENCODE})
    return provider


def _order_nous_balances(balances: list[dict]) -> list[dict]:
    """Put Total usable first: it is the headline figure; the rest keep their order."""
    if not isinstance(balances, list):
        return balances
    return sorted(
        balances,
        key=lambda item: 0
        if isinstance(item, dict) and str(item.get("label") or "").strip().lower() == "total usable"
        else 1,
    )


def _read_nous(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    try:
        from agent.account_usage import build_credits_view

        view = build_credits_view(timeout=10.0)
    except Exception as exc:
        if _not_configured(exc):
            return None
        return _error_provider("nous", "Nous Portal", "Subscription credits", source="Hermes account usage", error=_describe_error(exc))
    if not getattr(view, "logged_in", False):
        if _config_mentions(config, ("nous",)):
            return _needs_setup(
                "nous", "Nous Portal", "Subscription credits", source="Hermes account usage",
                hint="Sign in to Nous Portal with `hermes portal` (or `hermes auth add nous`).",
                link="https://portal.nousresearch.com", link_label="Open Nous Portal",
            )
        return None

    provider = _provider("nous", "Nous Portal", "Subscription credits", source="Hermes account usage")
    for raw_line in getattr(view, "balance_lines", ()) or ():
        line = str(raw_line).strip()
        if not line or line.startswith("📈"):
            continue
        match = re.match(r"^Provider:\s*\w+\s*\(([^)]+)\)", line)
        if match:
            provider["plan"] = match.group(1).strip()
            continue
        match = re.match(r"^Renews:\s*(.+)$", line)
        if match:
            when = _iso(match.group(1))
            if when:
                provider["resets"].append({"label": "Plan credits", "reset_at": when, "detail": None, "verb": "renew", "past": "renewed"})
            continue
        match = re.match(r"^(.+?):\s*\$([0-9][0-9,]*\.?[0-9]*)$", line)
        if match:
            balance = _balance(match.group(1).strip(), match.group(2).replace(",", ""))
            if balance:
                provider["balances"].append(balance)
            continue
        provider["notes"].append(line[:240])
    failure = getattr(view, "failure", None)
    if failure:
        provider["notes"].append(str(failure)[:200])
    provider["balances"] = _order_nous_balances(provider["balances"])
    topup = getattr(view, "topup_url", None)
    provider["links"].append({"label": "Open Nous Portal", "url": topup if isinstance(topup, str) and topup.startswith("https://") else LINK_NOUS})
    return provider


READERS: tuple[tuple[str, Callable[[Mapping[str, str], Mapping | None], dict | None]], ...] = (
    ("openai-codex", _read_codex),
    ("google-antigravity", _read_antigravity),
    ("venice", _read_venice),
    ("open-design", _read_opendesign),
    ("openrouter", _read_openrouter),
    ("opencode-go", _read_opencode_go),
    ("opencode-zen", _read_opencode_zen),
    ("nous", _read_nous),
)

_READER_NAMES = {
    "openai-codex": ("ChatGPT · Codex", "Codex subscription"),
    "google-antigravity": ("Google One AI", "Antigravity"),
    "venice": ("Venice AI", "API credits"),
    "open-design": ("OpenDesign", "Coding Plan & wallet"),
    "openrouter": ("OpenRouter", "API credits"),
    "opencode-go": ("OpenCode Go", "Subscription"),
    "opencode-zen": ("OpenCode Zen", "Credits & free models"),
    "nous": ("Nous Portal", "Subscription credits"),
}


def _safe_read(pid: str, reader, secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> dict | None:
    try:
        return reader(secrets, config, options)
    except Exception as exc:  # a reader bug must not hide the other providers
        name, subtitle = _READER_NAMES.get(pid, (pid, ""))
        return _error_provider(pid, name, subtitle, source="quota-sidebar", error=_describe_error(exc))


def read_all(secrets: Mapping[str, str], config: Mapping | None, options: Mapping | None = None) -> list[dict]:
    """Run every reader in parallel and return the configured providers in display order."""
    import contextvars

    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=len(READERS), thread_name_prefix="quota-sidebar") as pool:
        futures = {}
        for pid, reader in READERS:
            ctx = contextvars.copy_context()
            futures[pid] = pool.submit(ctx.run, _safe_read, pid, reader, secrets, config, options)
        for pid, _reader in READERS:
            try:
                out = futures[pid].result(timeout=45)
            except Exception:
                out = None
            if out is not None:
                results[pid] = out
    return [results[pid] for pid, _ in READERS if pid in results]


# --------------------------------------------------------------------------- #
# Snapshot cache
# --------------------------------------------------------------------------- #


ORDER_FILENAME = "order.json"
MAX_ORDER_ITEMS = 50
_ORDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")


def _clean_order(raw) -> list[str]:
    """Keep only well-formed, unique provider ids (lowercase), in order."""
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw[:MAX_ORDER_ITEMS]:
        if not isinstance(item, str):
            continue
        key = item.strip().lower()
        if key and key not in seen and _ORDER_ID_RE.match(key):
            seen.add(key)
            out.append(key)
    return out


def order_path() -> Path:
    from plugins.plugin_storage import plugin_data_dir

    return plugin_data_dir(PLUGIN_ID) / ORDER_FILENAME


def read_saved_order() -> list[str]:
    """The user's saved provider order (empty when never set)."""
    try:
        path = order_path()
        if path.stat().st_size > 16384:
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # missing file, unreadable, bad JSON, or no storage dir
        return []
    return _clean_order(data.get("order") if isinstance(data, dict) else data)


def save_order(order) -> list[str]:
    """Persist the provider order atomically; returns the cleaned list."""
    clean = _clean_order(order)
    path = order_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{ORDER_FILENAME}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"order": clean}, handle)
    os.replace(tmp, path)
    return clean


SETTINGS_FILENAME = "settings.json"
SETTINGS_LIMITS = {
    "refresh_seconds": (60, 3600, 300),
    "chip_cycle_seconds": (0, 3600, 10),
    "venice_rollover_day": (0, 31, 0),
    "opendesign_rollover_day": (0, 31, 0),
}


def settings_path() -> Path:
    from plugins.plugin_storage import plugin_data_dir

    return plugin_data_dir(PLUGIN_ID) / SETTINGS_FILENAME


def _clean_settings(raw) -> dict:
    """Validated preference values from *raw*: unknown keys and bad types dropped, numbers clamped."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key, (low, high, _default) in SETTINGS_LIMITS.items():
        if key not in raw:
            continue
        value = _int(raw.get(key))
        if value is not None:
            out[key] = max(low, min(high, value))
    if "hidden_providers" in raw:
        out["hidden_providers"] = _clean_order(raw.get("hidden_providers"))
    return out


def read_saved_settings() -> dict:
    """The user's saved preferences (empty when never set)."""
    try:
        path = settings_path()
        if path.stat().st_size > 16384:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # missing file, unreadable, bad JSON, or no storage dir
        return {}
    return _clean_settings(data)


def save_settings(values) -> dict:
    """Merge *values* over the saved preferences and persist them atomically."""
    merged = read_saved_settings()
    merged.update(_clean_settings(values))
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{SETTINGS_FILENAME}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(merged, handle)
    os.replace(tmp, path)
    return merged


def order_providers(providers: list[dict], order: list[str] | None) -> list[dict]:
    """Apply the user's ``provider_order``: listed ids first in that order, the rest follow."""
    if not order or not isinstance(order, (list, tuple)):
        return providers
    rank: dict[str, int] = {}
    for index, pid in enumerate(order):
        key = str(pid or "").strip().lower()
        if key and key not in rank:
            rank[key] = index
    fallback = (max(rank.values()) + 1) if rank else 0
    indexed = list(enumerate(providers))
    indexed.sort(key=lambda pair: (rank.get(str(pair[1].get("id", "")).lower(), fallback), pair[0]))
    return [provider for _index, provider in indexed]


def _balance_value(provider: dict, label: str) -> float | None:
    for balance in provider.get("balances") or []:
        if isinstance(balance, dict) and balance.get("label") == label:
            return _num(balance.get("value"))
    return None


def _epoch_reset(provider: dict) -> str | None:
    for reset in provider.get("resets") or []:
        if isinstance(reset, dict) and reset.get("label") == "DIEM epoch":
            value = reset.get("reset_at")
            return str(value) if value else None
    return None


def _monthly_reset(provider: dict) -> float | None:
    for reset in provider.get("resets") or []:
        if isinstance(reset, dict) and reset.get("label") == "Monthly renewal":
            return _parse_iso(reset.get("reset_at"))
    return None


def annotate_renewals(new: list[dict], previous: list[dict] | None, *, now: float) -> list[dict]:
    """Record balance increases and epoch rollovers between two readings.

    A balance that went up since the last reading is a renewal/top-up; a moved
    DIEM epoch boundary is the daily rollover. Events stay on the provider
    (newest first, at most three) so the pane can say "renewed 2 hr ago".
    """
    prev_by_id = {p.get("id"): p for p in (previous or []) if isinstance(p, dict) and p.get("id")}
    at = _iso(datetime.fromtimestamp(now, UTC))
    for provider in new:
        if not isinstance(provider, dict):
            continue
        prev = prev_by_id.get(provider.get("id"))
        if not isinstance(prev, dict) or prev.get("status") != "ok" or provider.get("status") != "ok":
            continue
        kept = [e for e in (prev.get("events") or []) if isinstance(e, dict)]
        fresh: list[dict] = []
        for label, unit in (("USD balance", "USD"), ("DIEM", "DIEM")):
            before, after = _balance_value(prev, label), _balance_value(provider, label)
            if before is None or after is None:
                continue
            delta = after - before
            if delta >= 0.005:
                fresh.append({
                    "label": f"{label} renewed",
                    "detail": f"+${delta:.2f}" if unit == "USD" else f"+{delta:.2f} DIEM",
                    "at": at,
                })
        old_epoch, new_epoch = _epoch_reset(prev), _epoch_reset(provider)
        if old_epoch and new_epoch and new_epoch != old_epoch:
            fresh.append({"label": "DIEM epoch rolled over", "detail": None, "at": at})
        old_month, new_month = _monthly_reset(prev), _monthly_reset(provider)
        if old_month is not None and new_month is not None and new_month != old_month and old_month <= now:
            fresh.append({"label": "Monthly rollover", "detail": None, "at": at})
        if fresh:
            provider["events"] = (fresh + kept)[:3]
        elif kept:
            provider["events"] = kept[:3]
    return new


def merge_providers(new: list[dict], previous: list[dict] | None) -> list[dict]:
    """Keep the last good reading of a provider whose fresh read failed."""
    prev_by_id = {p.get("id"): p for p in (previous or []) if isinstance(p, dict) and p.get("id")}
    merged: list[dict] = []
    for provider in new:
        prev = prev_by_id.get(provider.get("id"))
        if provider.get("status") == "error" and prev and prev.get("status") == "ok":
            kept = dict(prev)
            kept["stale"] = True
            kept["error"] = provider.get("error")
            kept["hint"] = provider.get("hint")
            merged.append(kept)
        else:
            merged.append(provider)
    return merged


def build_snapshot(providers: list[dict], *, now: float, refresh_interval: int) -> dict:
    return {
        "ok": True,
        "plugin": PLUGIN_ID,
        "version": VERSION,
        "refreshed_at": _iso(datetime.fromtimestamp(now, UTC)),
        "refresh_interval": refresh_interval,
        "providers": providers,
    }


def decorate(snapshot: dict | None, *, now: float, refreshing: bool, refresh_interval: int) -> dict:
    if not snapshot:
        return {
            "ok": True,
            "plugin": PLUGIN_ID,
            "version": VERSION,
            "refreshed_at": None,
            "refresh_interval": refresh_interval,
            "age_seconds": None,
            "stale": True,
            "refreshing": bool(refreshing),
            "providers": [],
        }
    out = dict(snapshot)
    providers = out.get("providers")
    if isinstance(providers, list):
        normalized = []
        changed = False
        for provider in providers:
            if isinstance(provider, dict) and provider.get("id") == "nous":
                balances = provider.get("balances") or []
                ordered = _order_nous_balances(balances)
                if ordered != balances:
                    provider = {**provider, "balances": ordered}
                    changed = True
            normalized.append(provider)
        if changed:
            out["providers"] = normalized
    interval = int(out.get("refresh_interval") or refresh_interval)
    refreshed_ts = _parse_iso(out.get("refreshed_at"))
    age = int(max(0.0, now - refreshed_ts)) if refreshed_ts is not None else None
    out["age_seconds"] = age
    out["stale"] = age is None or age > interval * 2
    out["refreshing"] = bool(refreshing)
    return out


class UsageMonitor:
    """Thread-safe snapshot cache shared by the pane API and the agent tool."""

    def __init__(self, *, cache_dir: Path | str | None = None, reader=read_all, clock: Callable[[], float] = time.time):
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._reader = reader
        self._clock = clock
        self._lock = threading.Lock()
        self._snapshot: dict | None = None
        self._refreshing = False
        self._last_attempt = 0.0

    # -- cache file -------------------------------------------------------- #

    def cache_path(self) -> Path:
        if self._cache_dir is not None:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            return self._cache_dir / CACHE_FILENAME
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir(PLUGIN_ID) / CACHE_FILENAME

    def _load_disk(self) -> dict | None:
        try:
            path = self.cache_path()
            if path.stat().st_size > 2_097_152:
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(data, dict) and isinstance(data.get("providers"), list):
            return data
        return None

    def _save_disk(self, snapshot: dict) -> None:
        try:
            path = self.cache_path()
            tmp = path.with_name(f".{CACHE_FILENAME}.{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(snapshot, handle)
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except OSError:
            pass

    # -- refresh ----------------------------------------------------------- #

    def refresh(
        self,
        secrets: Mapping[str, str],
        config: Mapping | None,
        *,
        interval: int,
        ctx=None,
        order: list[str] | None = None,
        options: Mapping | None = None,
    ) -> None:
        try:
            if ctx is not None:
                providers = ctx.run(self._reader, secrets, config, options)
            else:
                providers = self._reader(secrets, config, options)
            if not isinstance(providers, list):
                providers = []
            now = self._clock()
            with self._lock:
                previous = (self._snapshot or {}).get("providers")
                merged = merge_providers(providers, previous)
                merged = annotate_renewals(merged, previous, now=now)
                merged = order_providers(merged, order)
                snapshot = build_snapshot(merged, now=now, refresh_interval=interval)
                self._snapshot = snapshot
            self._save_disk(snapshot)
        except Exception:
            pass  # keep the last good snapshot; the next request retries
        finally:
            with self._lock:
                self._refreshing = False

    def get(
        self,
        secrets: Mapping[str, str],
        config: Mapping | None,
        *,
        force: bool = False,
        wait: float = 0.0,
        interval: int = REFRESH_INTERVAL_S,
        ctx=None,
        order: list[str] | None = None,
        options: Mapping | None = None,
    ) -> dict:
        interval = max(MIN_REFRESH_INTERVAL_S, int(interval or REFRESH_INTERVAL_S))
        now = self._clock()
        start = False
        thread: threading.Thread | None = None
        with self._lock:
            if self._snapshot is None:
                self._snapshot = self._load_disk()
            snapshot = self._snapshot
            age = None
            if snapshot:
                refreshed = _parse_iso(snapshot.get("refreshed_at"))
                age = (now - refreshed) if refreshed is not None else None
            due = force or snapshot is None or age is None or age >= interval
            cooldown = FORCE_COOLDOWN_S if force else MIN_REFRESH_INTERVAL_S
            allowed = (now - self._last_attempt) >= cooldown
            if due and allowed and not self._refreshing:
                self._refreshing = True
                self._last_attempt = now
                start = True
            refreshing = self._refreshing

        if start:
            thread = threading.Thread(
                target=self.refresh,
                args=(secrets, config),
                kwargs={"interval": interval, "ctx": ctx, "order": order, "options": options},
                name="quota-sidebar-refresh",
                daemon=True,
            )
            thread.start()
        if thread is not None and wait:
            thread.join(min(float(wait), 20.0))

        with self._lock:
            snapshot = self._snapshot
            refreshing = self._refreshing
        return decorate(snapshot, now=self._clock(), refreshing=refreshing, refresh_interval=interval)
