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
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException

router = APIRouter()

_PLUGIN_ID = "quota-sidebar"
_LOCK = threading.Lock()
_CORE = None
_MONITOR = None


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
    return (config if isinstance(config, dict) else {}), (settings if isinstance(settings, dict) else {})


def _interval(settings: dict) -> int:
    value = settings.get("refresh_seconds")
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 300
    return max(60, min(3600, number))


def _hidden(settings: dict) -> set[str]:
    value = settings.get("hidden_providers")
    if not isinstance(value, list):
        return set()
    return {str(item).strip().lower() for item in value if str(item).strip()}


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


@router.get("/health")
def health() -> dict[str, Any]:
    core = _core()
    return {"ok": True, "plugin": _PLUGIN_ID, "version": core.VERSION}


@router.get("/usage")
def usage() -> dict[str, Any]:
    """Return the cached snapshot, refreshing in the background when stale."""
    try:
        core = _core()
        config, settings = _settings()
        ctx = contextvars.copy_context()
        snapshot = _monitor().get(
            _collect_secrets(core),
            config,
            wait=8.0,
            interval=_interval(settings),
            ctx=ctx,
        )
        return _filtered(snapshot, _hidden(settings))
    except Exception as exc:  # never leak a credential through a traceback
        raise HTTPException(status_code=502, detail=f"usage snapshot unavailable ({type(exc).__name__})") from None


@router.post("/refresh")
def refresh() -> dict[str, Any]:
    """Force a refresh (coalesced; a short cooldown stops refresh spam)."""
    try:
        core = _core()
        config, settings = _settings()
        ctx = contextvars.copy_context()
        snapshot = _monitor().get(
            _collect_secrets(core),
            config,
            force=True,
            wait=0.0,
            interval=_interval(settings),
            ctx=ctx,
        )
        return _filtered(snapshot, _hidden(settings))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"usage refresh unavailable ({type(exc).__name__})") from None
