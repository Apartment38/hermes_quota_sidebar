"""Gateway-side API for the Hermes Quota Sidebar plugin.

The Desktop pane and the ``quota_sidebar`` tool both read this namespace. All
provider calls happen in the gateway (or the agent process), never in the
Desktop renderer, so credentials stay in Hermes' secret scope and the UI only
ever sees the scrubbed snapshot.
"""

from __future__ import annotations

import contextvars
import importlib.util
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query

router = APIRouter()

_PLUGIN_ID = "quota-sidebar"
_OPENDESIGN_CONTROL_KEY_ENV = "QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY"
_LOCK = threading.Lock()
_CORE = None
_MONITOR = None
# Pending device sign-ins, keyed by deviceId. The device secret never leaves the gateway.
_OD_PENDING: dict[str, dict] = {}


def _core():
    """Load the sibling reader module by path (the dashboard dir is not on sys.path)."""
    global _CORE
    with _LOCK:
        if _CORE is None:
            path = Path(__file__).with_name("quota_providers.py")
            spec = importlib.util.spec_from_file_location("quota_sidebar_providers", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[spec.name] = module  # publish only after a completed exec
            _CORE = module
    return _CORE


def _monitor():
    global _MONITOR
    core = _core()  # resolve outside _LOCK: _core() takes the same lock
    with _LOCK:
        if _MONITOR is None:
            _MONITOR = core.UsageMonitor()
        return _MONITOR


def _settings() -> tuple[dict, dict]:
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
    except Exception:
        config = {}
    entries = ((config.get("plugins") or {}).get("entries") or {}).get(_PLUGIN_ID) or {}
    settings = entries.get("settings") if isinstance(entries, dict) else {}
    merged = dict(settings) if isinstance(settings, dict) else {}
    try:
        merged.update(_core().read_saved_settings())
    except Exception:
        pass
    return (config if isinstance(config, dict) else {}), merged


def _interval(settings: dict) -> int:
    value = settings.get("refresh_seconds")
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 300
    return max(60, min(3600, number))


def _chip_cycle(settings: dict) -> int:
    value = settings.get("chip_cycle_seconds")
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 10
    return max(0, min(3600, number))


def _hidden(settings: dict) -> set[str]:
    value = settings.get("hidden_providers")
    if not isinstance(value, list):
        return set()
    return {str(item).strip().lower() for item in value if str(item).strip()}


def _order(settings: dict) -> list[str]:
    """Provider order: the saved order file (set by the settings page) wins, then a legacy setting."""
    saved = _core().read_saved_order()
    if saved:
        return saved
    value = settings.get("provider_order")
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _rollover_day(value) -> int:
    try:
        day = int(value)
    except (TypeError, ValueError):
        return 0
    return day if 1 <= day <= 31 else 0


def _options(settings: dict) -> dict:
    """Reader options derived from settings: user-declared monthly rollover days."""
    return {
        "venice_rollover_day": _rollover_day(settings.get("venice_rollover_day")),
        "opendesign_rollover_day": _rollover_day(settings.get("opendesign_rollover_day")),
    }


def _collect_secrets(core) -> dict[str, str]:
    """Read declared credentials inside the request's secret scope; never log them."""
    try:
        from agent.secret_scope import get_secret
    except Exception:
        return {}
    found: dict[str, str] = {}
    for name in core.SECRET_NAMES:
        try:
            value = get_secret(name)
        except Exception:
            value = None
        if isinstance(value, str) and value.strip():
            found[name] = value.strip()
    return found


def _filtered(snapshot: dict, hidden: set[str]) -> dict:
    if not hidden:
        return snapshot
    out = dict(snapshot)
    out["providers"] = [p for p in snapshot.get("providers", []) if str(p.get("id", "")).lower() not in hidden]
    return out


def _snapshot(force: bool, wait: float, *, include_hidden: bool = False) -> dict:
    core = _core()
    config, settings = _settings()
    ctx = contextvars.copy_context()
    snapshot = _monitor().get(
        _collect_secrets(core),
        config,
        force=force,
        wait=wait,
        interval=_interval(settings),
        ctx=ctx,
        order=_order(settings),
        options=_options(settings),
    )
    if include_hidden:
        snapshot = dict(snapshot)
        snapshot["hidden"] = sorted(_hidden(settings))
    else:
        snapshot = _filtered(snapshot, _hidden(settings))
    order = _order(settings)
    if order:
        # Apply the current order even when the cached snapshot predates it.
        snapshot["providers"] = core.order_providers(snapshot.get("providers", []), order)
    return snapshot


@router.get("/health")
def health() -> dict[str, Any]:
    core = _core()
    return {"ok": True, "plugin": _PLUGIN_ID, "version": core.VERSION}


@router.get("/usage")
def usage(include_hidden: bool = False) -> dict[str, Any]:
    """Return the cached snapshot, refreshing in the background when stale.

    ``include_hidden`` is for the settings page's order editor, which lists
    every detected provider (hidden ones included) so they keep their place.
    """
    try:
        return _snapshot(force=False, wait=8.0, include_hidden=include_hidden)
    except Exception as exc:  # never leak a credential through a traceback
        raise HTTPException(status_code=502, detail=f"usage snapshot unavailable ({type(exc).__name__})") from None


@router.post("/order")
def set_order(payload: dict = Body(...)) -> dict[str, Any]:
    """Save the provider order chosen in the settings page (or the pane's reorder buttons)."""
    try:
        order = _core().save_order(payload.get("order"))
    except OSError:
        raise HTTPException(status_code=500, detail="could not save the provider order") from None
    return {"ok": True, "order": order}


@router.post("/refresh")
def refresh() -> dict[str, Any]:
    """Force a refresh (coalesced; a short cooldown stops refresh spam)."""
    try:
        return _snapshot(force=True, wait=0.0)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"usage refresh unavailable ({type(exc).__name__})") from None


# --------------------------------------------------------------------------- #
# OpenDesign device sign-in ("Connect OpenDesign")
# --------------------------------------------------------------------------- #


@router.post("/opendesign/connect/start")
def opendesign_connect_start() -> dict[str, Any]:
    """Begin the same device-code sign-in the OpenDesign CLI runs.

    The renderer receives only the code and the approval page; the device
    secret stays here and is used to poll for the control key.
    """
    core = _core()
    try:
        started = core.opendesign_device_start()
    except core.FetchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:200]) from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OpenDesign sign-in unavailable ({type(exc).__name__})") from None

    device_id = started["device_id"]
    with _LOCK:
        # Keep the table small: drop anything already past its expiry.
        now = time.time()
        for key in [k for k, v in _OD_PENDING.items() if v.get("expires_ts", 0) < now]:
            _OD_PENDING.pop(key, None)
        _OD_PENDING[device_id] = {"secret": started["device_secret"], "expires_ts": started["expires_ts"]}
    return {
        "ok": True,
        "device_id": device_id,
        "user_code": started["user_code"],
        "activation_url": started["activation_url"],
        "interval": started["interval"],
        "expires_at": started["expires_at"],
    }


def _store_control_key(core, key: str) -> bool:
    """Persist the control key through Hermes' .env writer and refresh the live secret scope."""
    try:
        from hermes_cli.config import require_env_writable, save_env_value

        require_env_writable(_OPENDESIGN_CONTROL_KEY_ENV, "set")
        save_env_value(_OPENDESIGN_CONTROL_KEY_ENV, key)
    except Exception:
        return False
    try:
        from hermes_constants import get_hermes_home
        from agent.secret_scope import refresh_installed_secret_scope

        refresh_installed_secret_scope(Path(get_hermes_home()))
    except Exception:
        pass
    return True


@router.get("/opendesign/connect/status")
def opendesign_connect_status(device_id: str = Query(..., max_length=200)) -> dict[str, Any]:
    """Poll the device sign-in once. On approval the control key is stored server-side."""
    core = _core()
    with _LOCK:
        pending = _OD_PENDING.get(device_id)
        if pending is not None and pending.get("expires_ts", 0) < time.time():
            _OD_PENDING.pop(device_id, None)
            pending = None
    if pending is None:
        return {"ok": True, "status": "unknown"}
    try:
        state, detail = core.opendesign_device_poll(device_id, pending["secret"])
    except core.FetchError as exc:
        return {"ok": True, "status": "error", "error": str(exc)[:200]}
    except Exception as exc:
        return {"ok": True, "status": "error", "error": f"OpenDesign sign-in unavailable ({type(exc).__name__})"}
    if state == "connected" and detail:
        stored = _store_control_key(core, detail)
        with _LOCK:
            _OD_PENDING.pop(device_id, None)
        if not stored:
            return {"ok": True, "status": "error", "error": "Hermes could not store the control key in .env"}
        try:
            _snapshot(force=True, wait=0.0)
        except Exception:
            pass
        return {"ok": True, "status": "connected"}
    if state == "error":
        with _LOCK:
            _OD_PENDING.pop(device_id, None)
        return {"ok": True, "status": "error", "error": detail or "OpenDesign sign-in failed"}
    return {"ok": True, "status": "pending"}


@router.post("/opendesign/connect/cancel")
def opendesign_connect_cancel(device_id: str = Query("", max_length=200)) -> dict[str, Any]:
    with _LOCK:
        _OD_PENDING.pop(device_id, None)
    return {"ok": True}

# --------------------------------------------------------------------------- #
# Settings page: preferences snapshot + credential writes
# --------------------------------------------------------------------------- #

_SECRET_FIELDS = (
    {
        "key": "opendesign_control_key",
        "env": "QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY",
        "label": "OpenDesign control key",
        "description": "vela_ctrl_… — filled by Connect OpenDesign, or paste one from the OpenDesign desktop app sign-in.",
    },
    {
        "key": "opendesign_cookie",
        "env": "QUOTA_SIDEBAR_OPENDESIGN_COOKIE",
        "label": "OpenDesign console cookie",
        "description": "Alternative to the control key: the cookie: header from a signed-in open-design.ai/cloud dashboard request to amr-api.open-design.ai.",
    },
    {
        "key": "opencode_console_cookie",
        "env": "QUOTA_SIDEBAR_OPENCODE_COOKIE",
        "label": "OpenCode console cookie",
        "description": "The cookie: header (__Host-console_session=…) from a signed-in opencode.ai/console request.",
    },
    {
        "key": "venice_api_key",
        "env": "VENICE_API_KEY",
        "label": "Venice API key",
        "description": "From venice.ai/settings/api. Shared with Hermes' Venice provider.",
    },
    {
        "key": "opencode_go_api_key",
        "env": "OPENCODE_GO_API_KEY",
        "label": "OpenCode Go API key",
        "description": "From the OpenCode console Go subscription. Shared with Hermes' OpenCode Go provider.",
    },
    {
        "key": "opencode_zen_api_key",
        "env": "OPENCODE_ZEN_API_KEY",
        "label": "OpenCode Zen API key",
        "description": "Presence shows the OpenCode Zen card (its balance still needs the console cookie).",
    },
)


def _has_secret(env: str) -> bool:
    try:
        from agent.secret_scope import get_secret

        value = get_secret(env)
        if isinstance(value, str) and value.strip():
            return True
    except Exception:
        pass
    try:
        from hermes_cli.config import get_env_value

        value = get_env_value(env)
        return isinstance(value, str) and bool(value.strip())
    except Exception:
        return False


def _secrets_state() -> list[dict]:
    return [
        {
            "key": field["key"],
            "env": field["env"],
            "label": field["label"],
            "description": field["description"],
            "has_value": _has_secret(field["env"]),
        }
        for field in _SECRET_FIELDS
    ]


def _refresh_live_secrets() -> None:
    try:
        from hermes_constants import get_hermes_home
        from agent.secret_scope import refresh_installed_secret_scope

        refresh_installed_secret_scope(Path(get_hermes_home()))
    except Exception:
        pass


def _settings_payload() -> dict[str, Any]:
    _, settings = _settings()
    return {
        "refresh_seconds": _interval(settings),
        "chip_cycle_seconds": _chip_cycle(settings),
        "venice_rollover_day": _rollover_day(settings.get("venice_rollover_day")),
        "opendesign_rollover_day": _rollover_day(settings.get("opendesign_rollover_day")),
        "hidden_providers": sorted(_hidden(settings)),
    }


@router.get("/settings")
def settings_state() -> dict[str, Any]:
    """Current preferences and which credentials are set (never the values)."""
    return {"ok": True, "settings": _settings_payload(), "secrets": _secrets_state()}


@router.post("/settings")
def set_settings(payload: dict = Body(...)) -> dict[str, Any]:
    """Save the preferences chosen in the settings page (values are validated and clamped)."""
    try:
        _core().save_settings(payload.get("values"))
    except OSError:
        raise HTTPException(status_code=500, detail="could not save the settings") from None
    return {"ok": True, "settings": _settings_payload()}


@router.post("/settings/secrets")
def set_secrets(payload: dict = Body(...)) -> dict[str, Any]:
    """Write or clear plugin credentials in Hermes' .env (values never come back)."""
    by_key = {field["key"]: field for field in _SECRET_FIELDS}
    to_set = payload.get("set") if isinstance(payload.get("set"), dict) else {}
    to_clear = payload.get("clear") if isinstance(payload.get("clear"), list) else []
    try:
        from hermes_cli.config import remove_env_value, require_env_writable, save_env_value
    except Exception:
        raise HTTPException(status_code=503, detail="Hermes config writer unavailable") from None

    changed = False
    for key, value in to_set.items():
        field = by_key.get(str(key))
        if field is None or not isinstance(value, str):
            continue
        text = value.strip()
        if not text or len(text) > 8192:
            continue
        try:
            require_env_writable(field["env"], "set")
            save_env_value(field["env"], text)
        except Exception:
            raise HTTPException(status_code=400, detail=f"could not store the {field['label']}") from None
        changed = True
    for key in to_clear:
        field = by_key.get(str(key))
        if field is None:
            continue
        try:
            require_env_writable(field["env"], "remove")
            remove_env_value(field["env"])
        except Exception:
            raise HTTPException(status_code=400, detail=f"could not clear the {field['label']}") from None
        changed = True

    if changed:
        _refresh_live_secrets()
        try:
            _snapshot(force=True, wait=0.0)
        except Exception:
            pass
    return {"ok": True, "secrets": _secrets_state()}
