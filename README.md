# Hermes Quota Sidebar — Hermes plugin

Remaining AI quota and credits, reset times, and banked manual resets for the
providers configured in Hermes — in a **right-hand sidebar pane** in Hermes
Desktop, plus a small `quota_sidebar` tool for the agent.

It is **read-only**: it never spends credits, redeems a reset, changes a plan,
or writes to a provider account.

## What it shows

Only providers that are actually configured in Hermes appear. Each card keeps
its native units (a USD balance is a USD balance; a percentage window is a
percentage window) and is never combined with another provider.

| Card | Read path | What you get |
|---|---|---|
| **ChatGPT · Codex** | Hermes `agent.account_usage.fetch_account_usage("openai-codex", read_only=True)` | Plan, session + weekly windows, reset times, credits balance, **banked reset credits** (manual resets) |
| **Google One AI** (Antigravity) | Local `agy usage --json` (official CLI subcommand) | 5-hour and weekly remaining % per model group, reset times |
| **Venice AI** | `GET https://api.venice.ai/api/v1/api_keys/rate_limits` with `VENICE_API_KEY` | USD / DIEM balances, tier, DIEM epoch reset, key expiry |
| **OpenDesign** | Control key: `/api/v1/workspaces` → `/billing/preflight` + `/wallet/balance`; console cookie: `/billing/coding-plan-usage` + `/wallet/balance` | 5-hour and weekly Coding Plan windows, reset times, plan tier, wallet balance, Reset Cards (when returned) |
| **OpenRouter** | Hermes `fetch_account_usage("openrouter")` | Key spend limit window, credits balance, usage summary, reset cadence |
| **OpenCode Go** | Hermes `fetch_account_usage("opencode-go")` | Rolling 5-hour, weekly and monthly windows with reset times |
| **OpenCode Zen** | OpenCode Console API with a console cookie | Zen balance, 30-day spend, billing mode; notes that free models have per-model limits and no account quota |
| **Nous Portal** | Hermes `build_credits_view()` | Subscription, top-up, total and rollover credits, plan, renewal date |

A provider is shown when Hermes has a credential for it (or, for Antigravity,
when the `agy` CLI is installed). If a provider is referenced in the config but
its credential is missing, its card says what to set instead of guessing.

## Not scraped, not guessed

- **No browser automation, no cookie jars, no `.env`/`auth.json` reads.** Every
  credential comes through `agent.secret_scope.get_secret` or Hermes' own
  account-usage API.
- **No internal scraping of a logged-in website.** OpenDesign and OpenCode Zen
  have no public API for plan/credit quota (the OpenDesign `sk-amr` key gets
  `401` on billing endpoints; OpenCode Zen's balance is console-only). For
  those two, the plugin accepts a **control credential you paste** into the
  plugin's settings (OpenDesign control key / console cookie, OpenCode console
  cookie) and stores it in Hermes' secret scope (`.env`), never in
  `config.yaml`. The same read-only endpoints the providers' own clients use
  are called, with the credential you provided.
- **Outbound HTTP** goes through a small pinned-address helper: HTTPS only, no
  URL userinfo, every resolved address must be public (fail closed on mixed
  answers), no redirects, bounded response size, SNI + `Host` kept as the real
  hostname.
- **The `agy` subprocess** gets an explicit minimal environment (no secrets)
  and is killed with its process group plus a marker scan in `/proc`, so no
  detached child survives a probe.
- The snapshot sent to the renderer/tool contains no credential and no raw
  provider payload (Codex account id / email from the raw usage response are
  dropped).

## Install

```bash
hermes plugins install Apartment38/hermes_quota_sidebar
# or for local development:
ln -s /path/to/hermes_quota_sidebar ~/.hermes/plugins/quota-sidebar
hermes plugins enable quota-sidebar
```

Restart the gateway (`hermes gateway restart` from a shell outside it) so the
backend routes mount at `/api/plugins/quota-sidebar/`. The Desktop half is a
unified-package pane: the app copies `desktop/plugin.js` into
`~/.hermes/desktop-plugins/quota-sidebar/` on Rescan / app launch. Enable the
desktop half in **Capabilities → Plugins** if it is off.

Open the **Quota** tab in the right sidebar (it stacks with Overview / Files /
Review). If it is not visible: ⌘K → **Reload desktop plugins**, or
**Capabilities → Plugins → Rescan**.

## Settings (Settings → Plugins → Hermes Quota Sidebar)

| Key | Type | Purpose |
|---|---|---|
| `opendesign_control_key` | secret (`QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY`) | OpenDesign control key (`vela_ctrl_…`) from the desktop/CLI sign-in |
| `opendesign_cookie` | secret (`QUOTA_SIDEBAR_OPENDESIGN_COOKIE`) | Alternative: Cookie header from a signed-in cloud dashboard |
| `opencode_console_cookie` | secret (`QUOTA_SIDEBAR_OPENCODE_COOKIE`) | Cookie header from a signed-in opencode.ai console (`__Host-console_session`) |
| `venice_api_key` | secret (`VENICE_API_KEY`) | Reuses Hermes' existing Venice key |
| `opencode_go_api_key` | secret (`OPENCODE_GO_API_KEY`) | Reuses Hermes' existing OpenCode Go key |
| `opencode_zen_api_key` | secret (`OPENCODE_ZEN_API_KEY`) | Presence shows the OpenCode Zen card |
| `refresh_seconds` | int, default `300` (60–3600) | Background refresh interval |
| `hidden_providers` | list, default `[]` | Provider ids to leave out (`venice`, `nous`, …) |

Codex and Nous use the active Hermes sign-in (`requires_auth:
[openai-codex, nous]`); no key needs to be pasted for them.

## Tool

`quota_sidebar` — `op=read` (default) returns the cached snapshot and refreshes
in the background when stale; `op=refresh` asks for a fresh read; optional
`provider` filters to one id. Returns a JSON string. Read-only.

## Behaviour details

- **Cached, never blocking the pane.** The monitor reads providers in a
  background thread (bounded by `refresh_seconds`), serves the cached snapshot,
  and keeps the last good reading of a provider whose fresh read failed —
  labelled `stale` with the error. The first request waits up to 8 s for the
  initial read, then returns.
- **Reset tracking.** Each window carries `reset_at` (ISO 8601 UTC); the pane
  renders a live relative countdown. Balance-only providers carry a `resets`
  row (Venice DIEM epoch, Nous renewal, OpenRouter key reset cadence).
- **Manual resets.** Banked Codex reset credits (and OpenDesign Reset Cards
  when the API returns them) show as a count with the exact way to redeem.
  The plugin never redeems them for you.
- **Status.** `ok`, `needs_setup` (credential missing), `error` (read failed;
  the message is a scrubbed cause, never a secret).

## Provider notes and limits

- **Codex** shows the ChatGPT-backed Codex subscription quota, not an
  OpenAI API-platform balance.
- **Google One AI / Antigravity** needs the `agy` CLI on `PATH`, signed in
  (`agy login`). There is no web usage page for this subscription; the card
  links to the Google One AI plan page.
- **OpenDesign** needs a control key or console cookie. The inference key
  (`sk-amr-…`) is deliberately rejected by OpenDesign's billing endpoints and
  is not used here. Endpoints are the ones OpenDesign's own clients use and
  may change; a changed shape produces `unavailable` rather than a fabricated
  number.
- **OpenCode Go** needs `OPENCODE_GO_API_KEY`. **OpenCode Zen** balance needs a
  console cookie; **OpenCode Free** has no account quota to display and is
  noted on the Zen card.
- **Nous Portal** needs `hermes portal` (or `hermes auth add nous`).

## Development

```bash
python -m pytest tests -q
hermes plugins validate . --install-deps
hermes plugins doctor .
```

The suite uses a fake host and synthetic payloads; no test performs a network
call, launches a browser, or runs a provider CLI.

Layout:

```
plugin.yaml                 manifest (tools, requires_auth, config_schema)
__init__.py                 register(ctx) + quota_sidebar tool
dashboard/plugin_api.py     FastAPI routes: GET /usage, POST /refresh, GET /health
dashboard/quota_providers.py  readers, safe fetch, cache monitor (loaded by path)
desktop/plugin.js           right-sidebar pane (SDK-only imports, theme vars)
tests/                      registration, parsers, monitor/API helpers
```

## License

MIT
