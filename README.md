# Hermes Quota Sidebar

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
| **ChatGPT · Codex** | Hermes `agent.account_usage.fetch_account_usage("openai-codex", read_only=True)` | Plan, 5-hour + weekly windows, reset times, credits balance, **banked reset credits** (manual resets) |
| **Google One AI** (Antigravity) | Local `agy usage --json` (official CLI subcommand) | 5-hour and weekly remaining % per model group (each group's 5-hour meter above its weekly meter), reset times |
| **Venice AI** | `GET https://api.venice.ai/api/v1/api_keys/rate_limits` with `VENICE_API_KEY` | USD / DIEM balances, tier, DIEM epoch reset, key expiry, **monthly renewal** (from `venice_rollover_day`), **renewal events** (balance increases, epoch and monthly rollovers between refreshes) |
| **OpenDesign** | Control key (from the **Connect OpenDesign** button or pasted) → `/billing/preflight` + `/wallet/balance`; console cookie → `/billing/coding-plan-usage` + `/wallet/balance` | 5-hour and weekly Coding Plan windows, reset times, plan tier, wallet balance, **monthly renewal** (from `opendesign_rollover_day`), Reset Cards (when returned) |
| **OpenRouter** | Hermes `fetch_account_usage("openrouter")` | Key spend limit window, credits balance, usage summary, reset cadence |
| **OpenCode Go** | Hermes `fetch_account_usage("opencode-go")` | Rolling 5-hour, weekly and monthly windows with reset times |
| **OpenCode Zen** | OpenCode Console API with a console cookie | Zen balance, 30-day spend, billing mode; notes that free models have per-model limits and no account quota |
| **Nous Portal** | Hermes `build_credits_view()` | Subscription, top-up, total and rollover credits, plan, renewal date |

A provider is shown when Hermes has a credential for it (or, for Antigravity,
when the `agy` CLI is installed). If a provider is referenced in the config but
its credential is missing, its card says what to set instead of guessing.

### Sidebar controls

- **Usage bars** are full at 100% left and shrink as quota is used.
- **Collapse** a provider with the chevron in its header (state is remembered
  per provider in the app's plugin storage). A collapsed card still shows its
  plan and a one-line summary (`5-hour 11% · Weekly 75%`, or the balance).
- **Reorder** in **Settings → Plugins → Hermes Quota Sidebar** (the landing
  page lists the detected providers; drag a row or select one and use
  **Move up** / **Move down**). The pane header's pencil button does the same
  thing as a shortcut.
- **Refresh** re-reads every provider in the background (short cooldown).

### Status bar chip

The status bar carries a small chip that cycles through the monitored providers
every `chip_cycle_seconds` (default `10`): `Codex Weekly 75%`, `Venice $8.93`,
`OpenDesign Weekly 97%`. It shows the tightest window when the provider has
windows, otherwise its first balance. Clicking the chip reveals the Quota pane
in the right sidebar. Set **Status bar cycle (s)** in the plugin settings to
change the interval; set it to `0` to pin the chip to the provider of the
focused chat (read from the gateway's `model.options` for that session) instead.
A provider the plugin does not monitor (such as a local model) shows no chip
when pinned; when cycling it simply is not part of the rotation.
Closing the Quota pane keeps the plugin enabled and the status bar chip in
place; clicking the chip opens the pane again.

## Getting credentials

Credentials live in Hermes' `.env` through its secret scope; nothing is pasted
into `config.yaml`. Set them in **Settings → Plugins → Hermes Quota Sidebar →
Credentials** (or add the env var to `~/.hermes/.env` yourself).

| Provider | What it needs | How to get it |
|---|---|---|
| **ChatGPT · Codex** | Hermes' own Codex sign-in | `hermes auth add openai-codex` (or sign in from the Desktop app). Nothing to paste. |
| **Google One AI** (Antigravity) | The `agy` CLI, signed in | Install the Antigravity CLI, then `agy login`. Verify with `agy usage --json` in a terminal. |
| **Venice AI** | `VENICE_API_KEY` | Create a key at <https://venice.ai/settings/api> and add it in Hermes (Settings → Providers, or the plugin's Venice API key field). Any key type reports its own balances and rate limits. |
| **OpenRouter** | `OPENROUTER_API_KEY` | Create a key at <https://openrouter.ai/keys> and add it in Hermes. |
| **OpenCode Go** | `OPENCODE_GO_API_KEY` | Sign in at <https://opencode.ai/console>, open **Go subscription**, create an API key, add it in Hermes. |
| **OpenCode Zen** | Console cookie (`QUOTA_SIDEBAR_OPENCODE_COOKIE`); `OPENCODE_ZEN_API_KEY` to show the card | Sign in at <https://opencode.ai/console> → DevTools (**F12**) → **Network** → reload → pick any request under `opencode.ai/console/api/…` → **Copy → Copy request headers** → copy the value of the `cookie:` line (it contains `__Host-console_session=…`) → paste into **OpenCode console cookie**. API keys cannot read the Zen balance. |
| **OpenDesign** | Control key (`QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY`) **or** console cookie (`QUOTA_SIDEBAR_OPENDESIGN_COOKIE`) | **Easiest:** click **Connect OpenDesign** on the card, approve the 6-character code at the page it opens; the control key is stored for you. **Or** paste a cookie: sign in at <https://open-design.ai/cloud/dashboard> → **F12** → **Network** → reload → pick a request to `amr-api.open-design.ai` (e.g. `…/wallet/balance` or `…/coding-plan-usage`) → copy the `cookie:` request header value (`__Secure-better-auth.session_token=…`) → paste into **OpenDesign console cookie**. The `sk-amr-…` inference key from **API keys** cannot read plan quota. |
| **Nous Portal** | Hermes' Nous sign-in | `hermes portal` (or `hermes auth add nous`). Nothing to paste. |

Cookies expire; when one does, the card says the credential was rejected
(HTTP 401) and you paste a fresh one. The **Connect OpenDesign** control key
does not expire with the browser session.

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

The plugin's settings page has four sections:

- **Providers** — the detected providers are listed with drag handles and
  up/down buttons for reordering, plus a **Show** checkbox per row to include
  or hide it from the Quota pane and status bar. Order and visibility save
  automatically; the order is saved to `order.json` in the plugin's data dir
  and applies to the Quota pane, the status bar chip and the `quota_sidebar`
  tool.
- **Refresh & status bar** — refresh interval and status bar cycle interval
  (seconds per provider, `0` = focused chat provider only). Values validate on
  blur or Enter and save automatically.
- **Monthly renewals** — the Venice and OpenDesign rollover days (1–31, UTC;
  `0` = off), saved automatically like the other settings.
- **Credentials** — grouped by provider (OpenDesign, OpenCode, Venice AI).
  Each credential shows `Set` / `Not set`, with **Add**/**Replace** to expand a
  paste field (explicit **Save** / **Cancel**) and **Clear** with an inline
  confirmation. Long instructions live behind **Where to find it**. Values are
  written to Hermes' `.env` through its secret scope and are never shown again.

Preferences are stored in `settings.json` in the plugin's data dir (values
still in `plugins.entries.quota-sidebar.settings` of `config.yaml` are read as
a fallback). The manifest declares no `config_schema`, so the entry is a single
page — no extra "Agent settings" sub-page.

| Key | Type | Purpose |
|---|---|---|
| `opendesign_control_key` | secret (`QUOTA_SIDEBAR_OPENDESIGN_CONTROL_KEY`) | OpenDesign control key (`vela_ctrl_…`); filled by **Connect OpenDesign** or pasted |
| `opendesign_cookie` | secret (`QUOTA_SIDEBAR_OPENDESIGN_COOKIE`) | Alternative: Cookie header from a signed-in cloud dashboard |
| `opencode_console_cookie` | secret (`QUOTA_SIDEBAR_OPENCODE_COOKIE`) | Cookie header from a signed-in opencode.ai console (`__Host-console_session`) |
| `venice_api_key` | secret (`VENICE_API_KEY`) | Reuses Hermes' existing Venice key |
| `opencode_go_api_key` | secret (`OPENCODE_GO_API_KEY`) | Reuses Hermes' existing OpenCode Go key |
| `opencode_zen_api_key` | secret (`OPENCODE_ZEN_API_KEY`) | Presence shows the OpenCode Zen card |
| `refresh_seconds` | int, default `300` (60–3600) | Background refresh interval |
| `chip_cycle_seconds` | int, default `10` (0–3600) | Seconds the status bar chip shows each provider; `0` pins it to the focused chat provider |
| `venice_rollover_day` | int, default `0` (off) | Day of the month (1–31, UTC) the Venice subscription credits renew |
| `opendesign_rollover_day` | int, default `0` (off) | Day of the month (1–31, UTC) the OpenDesign credit balance renews |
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
- **Venice renewal monitoring.** Between two readings the monitor records a
  `USD balance renewed +$X` / `DIEM renewed` event when a balance goes up, and
  a `DIEM epoch rolled over` event when the daily epoch boundary moves. The
  last three events stay on the Venice card with relative times.
- **Monthly rollovers.** Neither Venice nor OpenDesign exposes the monthly
  subscription/credit renewal date to the credentials the plugin can read, so
  the card shows a `Monthly renewal` row when you set the day in
  `venice_rollover_day` / `opendesign_rollover_day` (1–31, UTC; days past the
  end of a month clamp to its last day). When that day passes, the next
  reading records a `Monthly rollover` event.
- **Manual resets.** Banked Codex reset credits (and OpenDesign Reset Cards
  when the API returns them) show as a count with the exact way to redeem.
  The plugin never redeems them for you.
- **Status.** `ok`, `needs_setup` (credential missing), `error` (read failed;
  the message is a scrubbed cause, never a secret).

## Not scraped, not guessed

- **No browser automation, no cookie jars, no `.env`/`auth.json` reads.** Every
  credential comes through `agent.secret_scope.get_secret` or Hermes' own
  account-usage API.
- **OpenDesign and OpenCode Zen** have no public API for plan/credit quota (the
  OpenDesign `sk-amr` key gets `401` on billing endpoints; OpenCode Zen's
  balance is console-only). For those two the plugin uses a credential you
  provide: the **Connect OpenDesign** button runs OpenDesign's own device-code
  sign-in (the flow `vela login` uses), keeps the device secret in the gateway,
  and stores only the resulting control key via Hermes' `.env` writer; a pasted
  console cookie is stored the same way. The plugin calls the read-only
  endpoints those clients use, with your credential.
- **Outbound HTTP** goes through a pinned-address helper: HTTPS only, no URL
  userinfo, every resolved address must be public (fail closed on mixed
  answers), no redirects, bounded response size, SNI + `Host` kept as the real
  hostname.
- **The `agy` subprocess** gets an explicit minimal environment (no secrets)
  and is killed with its process group plus a marker scan in `/proc`, so no
  detached child survives a probe.
- The snapshot sent to the renderer/tool contains no credential and no raw
  provider payload (Codex account id / email from the raw usage response are
  dropped).

## Provider notes and limits

- **Codex** shows the ChatGPT-backed Codex subscription quota, not an
  OpenAI API-platform balance.
- **Google One AI / Antigravity** needs the `agy` CLI on `PATH`, signed in
  (`agy login`). Each model group stays together, with its 5-hour meter above
  its weekly meter. There is no web usage page for this subscription; the card
  links to the Google One AI plan page.
- **Venice AI** reports the DIEM epoch reset and key expiry itself; the monthly
  subscription renewal date is not exposed by the key endpoint, so set
  `venice_rollover_day` if you want it tracked.
- **OpenDesign** accepts the control key (preferred, from Connect) or a
  console cookie. The inference key (`sk-amr-…`) is deliberately rejected by
  OpenDesign's billing endpoints and is not used here. Its monthly credit
  renewal date is not exposed either — set `opendesign_rollover_day` to track
  it. Endpoints are the ones OpenDesign's own clients use and may change; a
  changed shape produces `unavailable` rather than a fabricated number.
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
plugin.yaml                   manifest (tools, requires_auth)
__init__.py                   register(ctx) + quota_sidebar tool
dashboard/plugin_api.py       FastAPI routes: /usage, /refresh, /health, /opendesign/connect/*
dashboard/quota_providers.py  readers, safe fetch, cache monitor (loaded by path)
desktop/plugin.js             right-sidebar pane (SDK-only imports, theme vars)
tests/                        registration, parsers, monitor/API helpers
```

## License

MIT
