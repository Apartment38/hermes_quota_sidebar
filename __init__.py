"""quota-sidebar: remaining AI quota and credits in a Desktop sidebar panel.

Hermes calls ``register(ctx)`` once at load time. Registration is offline and
fast; the readers load lazily inside the tool handler.
"""

from __future__ import annotations

import contextvars
import importlib.util
import inspect
import json
import sys
import threading
from pathlib import Path

TOOLSET = "quota-sidebar"
PLUGIN_ID = "quota-sidebar"
VERSION = "0.8.2"

SCHEMA = {
    "name": "quota_sidebar",
    "description": (
        "Read the user's remaining AI quota and credits for the providers configured in Hermes "
        "(ChatGPT/Codex, Google One AI via the Antigravity CLI, Venice, OpenDesign, OpenRouter, "
        "OpenCode Go/Zen, Nous Portal). op=read returns the cached snapshot and refreshes it in "
        "the background when stale; op=refresh asks for a fresh read. Read-only: never redeems "
        "a reset, spends credits or changes a plan."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": ["read", "refresh"], "description": "read (default) or refresh"},
            "provider": {
                "type": "string",
                "description": "Optional provider id to return alone, e.g. openai-codex, venice, openrouter, nous.",
            },
        },
        "additionalProperties": False,
    },
}

_LOCK = threading.Lock()
_CORE = None
_MONITOR = None


def _core():
    global _CORE
    with _LOCK:
        if _CORE is None:
            path = Path(__file__).resolve().parent / "dashboard" / "quota_providers.py"
            spec = importlib.util.spec_from_file_location("quota_sidebar_providers", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[spec.name] = module
            _CORE = module
    return _CORE


def _monitor(core):
    global _MONITOR
    with _LOCK:
        if _MONITOR is None:
            _MONITOR = core.UsageMonitor()
    return _MONITOR


def _settings() -> dict:
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
    except Exception:
        return {}
    entries = ((config.get("plugins") or {}).get("entries") or {}).get(PLUGIN_ID) or {}
    settings = entries.get("settings") if isinstance(entries, dict) else {}
    merged = dict(settings) if isinstance(settings, dict) else {}
    try:
        merged.update(_core().read_saved_settings())
    except Exception:
        pass
    return merged


def _secrets(core) -> dict[str, str]:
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


def _handler(args: dict | None = None, **_kwargs) -> str:
    args = args or {}
    op = str(args.get("op") or "read")
    if op not in ("read", "refresh"):
        return json.dumps({
            "ok": False,
            "code": "bad_op",
            "error": f"unknown op {op!r}",
            "fix": "Use op=read or op=refresh.",
        })
    try:
        core = _core()
        settings = _settings()
        try:
            from hermes_cli.config import load_config_readonly

            config = load_config_readonly()
        except Exception:
            config = {}
        try:
            interval = max(60, min(3600, int(settings.get("refresh_seconds") or 300)))
        except (TypeError, ValueError):
            interval = 300
        order = core.read_saved_order()
        if not order:
            order = settings.get("provider_order")
            order = [str(item).strip() for item in order if str(item).strip()] if isinstance(order, list) else []
        options = {}
        for key in ("venice_rollover_day", "opendesign_rollover_day"):
            try:
                day = int(settings.get(key) or 0)
            except (TypeError, ValueError):
                day = 0
            options[key] = day if 1 <= day <= 31 else 0
        snapshot = _monitor(core).get(
            _secrets(core),
            config if isinstance(config, dict) else {},
            force=(op == "refresh"),
            wait=8.0,
            interval=interval,
            ctx=contextvars.copy_context(),
            order=order,
            options=options,
        )
        hidden = settings.get("hidden_providers")
        if isinstance(hidden, list):
            hidden_ids = {str(item).strip().lower() for item in hidden if str(item).strip()}
            snapshot["providers"] = [p for p in snapshot.get("providers", []) if str(p.get("id", "")).lower() not in hidden_ids]
        if order:
            snapshot["providers"] = core.order_providers(snapshot.get("providers", []), order)
        wanted = str(args.get("provider") or "").strip().lower()
        if wanted:
            snapshot["providers"] = [p for p in snapshot.get("providers", []) if str(p.get("id", "")).lower() == wanted]
            if not snapshot["providers"]:
                snapshot["note"] = f"provider {wanted!r} is not configured or is hidden"
        return json.dumps({"ok": True, **snapshot})
    except Exception as exc:
        return json.dumps({
            "ok": False,
            "code": "usage_unavailable",
            "error": type(exc).__name__,
            "fix": "Check the Hermes gateway log; the provider credentials were not changed.",
        })


def _register_tool_compat(register, **kwargs) -> None:
    """Pass only keywords this host's register_tool accepts."""
    try:
        params = inspect.signature(register).parameters
    except (TypeError, ValueError):
        params = {}
    if params and not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        kwargs = {k: v for k, v in kwargs.items() if k in params}
    register(**kwargs)


def register(ctx) -> None:
    _register_tool_compat(
        ctx.register_tool,
        name="quota_sidebar",
        toolset=TOOLSET,
        schema=SCHEMA,
        handler=_handler,
        description=SCHEMA["description"],
    )
