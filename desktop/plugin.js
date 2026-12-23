/**
 * Hermes Quota Sidebar — remaining AI quota, credits, reset times and banked
 * manual resets for the providers configured in Hermes, as a right-hand
 * sidebar pane.
 *
 * Data comes from this plugin's own gateway namespace (`ctx.rest('/usage')`,
 * `ctx.rest('/refresh')`). The renderer never sees a credential and never
 * calls a provider directly. Read-only: nothing here spends or redeems.
 */

import {
  Badge,
  Button,
  EmptyState,
  GlyphSpinner,
  STATUSBAR_AREAS,
  ScrollArea,
  Tip,
  atom,
  haptic,
  host,
  icons,
  queryClient,
  relativeTime,
  useMutation,
  useQuery,
  useQueryClient,
  useValue
} from '@hermes/plugin-sdk'
import { useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'quota-sidebar'
const VERSION = '0.8.1'
const QUERY_KEY = [ID, 'usage']
const TICK_MS = 30000
const POLL_MS = 60000
const REFRESH_POLL_MS = 2000
const CHIP_CYCLE_DEFAULT = 10
const COLLAPSED_KEY = 'collapsed'
const OPENDESIGN_ID = 'open-design'
const PANE_ID = `${ID}:usage-pane`
const WORKSPACE_KEY = `${ID}:usage-pane`
const WORKSPACE_PANE_ID = `plugin-workspace:${WORKSPACE_KEY}`
const PANE_CLOSED_KEY = 'paneClosed'
let quotaWorkspaceCloser = null
let quotaClosingForDispose = false
const CHIP_SHORT_NAMES = {
  'openai-codex': 'Codex',
  'google-antigravity': 'Google One',
  venice: 'Venice',
  'open-design': 'OpenDesign',
  openrouter: 'OpenRouter',
  'opencode-go': 'OpenCode Go',
  'opencode-zen': 'OpenCode Zen',
  nous: 'Nous'
}

/** Shared clock so every countdown re-renders together, without a bare timer. */
const nowAtom = atom(Date.now())

const MUTED = 'var(--ui-text-tertiary)'
const SECONDARY = 'var(--ui-text-secondary)'
const PRIMARY = 'var(--ui-text-primary)'
const ACCENT = 'var(--ui-accent)'
const TRACK = 'color-mix(in srgb, var(--ui-text-quaternary) 22%, transparent)'
const TINT = 'color-mix(in srgb, var(--ui-accent) 10%, transparent)'
const DIVIDER = '1px solid var(--ui-stroke-secondary)'

function moneyText(value, unit) {
  if (typeof value !== 'number' || !isFinite(value)) return ''
  if (unit === 'USD') return `$${value.toFixed(2)}`
  if (unit === 'DIEM') return `${value.toFixed(2)} DIEM`
  if (unit === 'credits') return `${Math.round(value)}`
  return `${value}`
}

function resetText(resetAt, now) {
  const ts = Date.parse(resetAt || '')
  if (!isFinite(ts)) return null
  return `${ts <= now ? 'reset' : 'resets'} ${relativeTime(ts, now)}`
}

function whenText(resetAt, now, verb, pastVerb) {
  const ts = Date.parse(resetAt || '')
  if (!isFinite(ts)) return null
  const past = ts <= now
  return `${past ? pastVerb || verb || 'resets' : verb || 'resets'} ${relativeTime(ts, now)}`
}

/** Full at 100% left, shrinking as quota is used. */
function Bar({ remaining }) {
  const value = Math.max(0, Math.min(100, typeof remaining === 'number' && isFinite(remaining) ? remaining : 0))
  return jsx('div', {
    role: 'progressbar',
    'aria-label': 'remaining',
    'aria-valuemin': 0,
    'aria-valuemax': 100,
    'aria-valuenow': Math.round(value),
    style: { height: 4, borderRadius: 999, overflow: 'hidden', background: TRACK },
    children: jsx('div', {
      style: {
        width: `${value}%`,
        height: '100%',
        borderRadius: 999,
        background: ACCENT,
        transition: 'width 200ms ease'
      }
    })
  })
}

function WindowRow({ win, now }) {
  const used = typeof win.used_percent === 'number' ? win.used_percent : null
  const remaining =
    typeof win.remaining_percent === 'number' ? win.remaining_percent : used !== null ? 100 - used : null
  const reset = win.reset_at ? resetText(win.reset_at, now) : null
  const detail = win.detail || null
  const low = remaining !== null && remaining <= 15

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: 4 },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'baseline', gap: 6 },
        children: [
          jsx('span', {
            style: {
              flex: '1 1 auto',
              minWidth: 0,
              fontSize: '0.72rem',
              color: SECONDARY,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap'
            },
            title: win.scope === 'model' ? `${win.label} (model-scoped)` : win.label,
            children: win.label
          }),
          remaining !== null
            ? jsx('span', {
                style: {
                  fontSize: '0.72rem',
                  color: PRIMARY,
                  fontWeight: 500,
                  fontVariantNumeric: 'tabular-nums',
                  whiteSpace: 'nowrap'
                },
                children: `${Math.round(remaining)}% left`
              })
            : null,
          low ? jsx(Badge, { variant: 'warn', size: 'xs', children: 'low' }) : null
        ]
      }),
      remaining !== null ? jsx(Bar, { remaining }) : null,
      reset
        ? jsx('span', {
            style: { fontSize: '0.66rem', color: MUTED },
            title: win.reset_at || undefined,
            children: reset
          })
        : null,
      detail
        ? jsx('span', {
            style: { fontSize: '0.66rem', color: MUTED },
            children: detail
          })
        : null
    ]
  })
}

function LinkRow({ link, onOpen }) {
  return jsxs('button', {
    type: 'button',
    onClick: () => onOpen(link.url),
    style: {
      display: 'inline-flex',
      alignItems: 'center',
      gap: 3,
      alignSelf: 'flex-start',
      padding: 0,
      border: 'none',
      background: 'none',
      cursor: 'pointer',
      color: ACCENT,
      fontSize: '0.68rem'
    },
    children: [
      jsx('span', { children: link.label }, 'label'),
      jsx(icons.ArrowUpRight, { size: 11, 'aria-hidden': true }, 'icon')
    ]
  })
}

function providerSummary(provider) {
  const parts = []
  for (const win of (provider.windows || []).slice(0, 2)) {
    if (typeof win.remaining_percent === 'number') parts.push(`${win.label} ${Math.round(win.remaining_percent)}%`)
  }
  if (!parts.length) {
    const balance = (provider.balances || [])[0]
    if (balance) {
      const text = moneyText(balance.value, balance.unit)
      if (text) parts.push(text)
    }
  }
  if (!parts.length && provider.status === 'needs_setup') parts.push('needs setup')
  if (!parts.length && provider.error) parts.push(provider.error)
  return parts.join(' · ')
}

function statusLabel(provider) {
  if (provider.stale) return 'stale'
  if (provider.status === 'needs_setup') return 'needs setup'
  if (provider.status === 'error') return 'error'
  return null
}

function IconButton({ label, onClick, disabled, children }) {
  return jsx(Tip, {
    label,
    children: jsx(Button, {
      variant: 'ghost',
      size: 'icon',
      'aria-label': label,
      disabled: Boolean(disabled),
      onClick,
      children
    })
  })
}

/** "Connect OpenDesign": the same device-code sign-in the official CLI runs. */
function ConnectPanel({ ctx }) {
  const client = useQueryClient()
  const [session, setSession] = useState(null)
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState(null)

  const start = async () => {
    setStarting(true)
    setError(null)
    try {
      const started = await ctx.rest('/opendesign/connect/start', { method: 'POST' })
      if (!started || !started.ok || !started.device_id) throw new Error('start failed')
      setSession({
        deviceId: started.device_id,
        userCode: started.user_code || '',
        activationUrl: started.activation_url || '',
        interval: started.interval || 2
      })
    } catch (err) {
      setError('Could not start the OpenDesign sign-in.')
    } finally {
      setStarting(false)
    }
  }

  const cancel = async () => {
    const deviceId = session && session.deviceId
    setSession(null)
    if (!deviceId) return
    try {
      await ctx.rest(`/opendesign/connect/cancel?deviceId=${encodeURIComponent(deviceId)}`, { method: 'POST' })
    } catch (err) {
      /* best-effort */
    }
  }

  const poll = useQuery({
    queryKey: [ID, 'od-connect', session && session.deviceId],
    queryFn: () => ctx.rest(`/opendesign/connect/status?deviceId=${encodeURIComponent(session.deviceId)}`),
    enabled: Boolean(session && session.deviceId),
    staleTime: 0,
    refetchInterval: query => {
      const state = query.state.data && query.state.data.status
      return state === 'pending' ? Math.max(2000, (session.interval || 2) * 1000) : false
    }
  })

  const state = poll.data && poll.data.status
  useEffect(() => {
    if (state === 'connected') {
      haptic('tap')
      setSession(null)
      client.invalidateQueries({ queryKey: QUERY_KEY })
      client.invalidateQueries({ queryKey: [ID, 'od-connect'] })
    }
  }, [state])

  const openApproval = () => {
    const url = session && session.activationUrl
    if (typeof url !== 'string' || !url.startsWith('https://')) return
    try {
      if (new URL(url).hostname.endsWith('open-design.ai')) void ctx.os.openExternal(url)
    } catch (err) {
      /* ignore a malformed URL */
    }
  }

  if (!session) {
    return jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 4 }, children: [
      jsx(Button, {
        variant: 'secondary',
        size: 'xs',
        disabled: starting,
        onClick: () => void start(),
        children: starting ? 'Starting sign-in…' : 'Connect OpenDesign'
      }),
      error ? jsx('span', { style: { fontSize: '0.66rem', color: MUTED }, children: error }) : null
    ] })
  }

  const failed = state === 'error' || state === 'unknown'
  const failureText = failed
    ? (poll.data && poll.data.error) || 'The sign-in request expired — start again.'
    : null

  return jsxs('div', {
    style: {
      display: 'flex',
      flexDirection: 'column',
      gap: 6,
      padding: '7px 8px',
      borderRadius: 4,
      background: TINT
    },
    children: [
      jsx('span', { style: { fontSize: '0.68rem', color: SECONDARY }, children: 'Approve this code in OpenDesign:' }),
      jsx('span', {
        style: {
          fontSize: '0.95rem',
          fontWeight: 700,
          letterSpacing: '0.06em',
          color: PRIMARY,
          fontVariantNumeric: 'tabular-nums'
        },
        children: session.userCode || '—'
      }),
      failureText
        ? jsx('span', { style: { fontSize: '0.66rem', color: MUTED }, children: failureText })
        : jsx('span', {
            style: { fontSize: '0.66rem', color: MUTED },
            children: 'Waiting for approval… this finishes by itself.'
          }),
      jsxs('div', { style: { display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }, children: [
        jsx(Button, {
          variant: 'secondary',
          size: 'xs',
          disabled: !session.activationUrl,
          onClick: openApproval,
          children: 'Open approval page'
        }),
        jsx(Button, {
          variant: 'ghost',
          size: 'xs',
          onClick: () => void cancel(),
          children: failed ? 'Start over' : 'Cancel'
        })
      ] })
    ]
  })
}

function ProviderCard({ provider, now, onOpen, ctx, collapsed, onToggleCollapse, editing, canMoveUp, canMoveDown, onMove }) {
  const status = statusLabel(provider)
  const summary = collapsed ? providerSummary(provider) : ''

  const header = jsxs('div', {
    style: { display: 'flex', alignItems: 'center', gap: 4, minWidth: 0 },
    children: [
      jsx('button', {
        type: 'button',
        'aria-expanded': !collapsed,
        'aria-label': collapsed ? `Expand ${provider.name}` : `Collapse ${provider.name}`,
        onClick: onToggleCollapse,
        style: {
          display: 'inline-flex',
          alignItems: 'center',
          padding: 0,
          border: 'none',
          background: 'none',
          cursor: 'pointer',
          color: MUTED
        },
        children: jsx(collapsed ? icons.ChevronRight : icons.ChevronDown, { size: 13, 'aria-hidden': true })
      }),
      jsx('span', {
        style: {
          fontSize: '0.8rem',
          fontWeight: 600,
          color: PRIMARY,
          minWidth: 0,
          overflow: 'hidden',
          textOverflow: 'ellipsis',
          whiteSpace: 'nowrap'
        },
        title: provider.subtitle || provider.name,
        children: provider.name
      }),
      provider.plan ? jsx(Badge, { variant: 'muted', size: 'xs', children: provider.plan }) : null,
      status
        ? jsx('span', { style: { marginLeft: 'auto', fontSize: '0.64rem', color: MUTED, whiteSpace: 'nowrap' }, children: status })
        : null,
      editing
        ? jsxs('span', { style: { marginLeft: status ? 4 : 'auto', display: 'inline-flex', gap: 2 }, children: [
            jsx(IconButton, {
              label: 'Move up',
              disabled: !canMoveUp,
              onClick: () => onMove(-1),
              children: jsx(icons.ChevronUp, { size: 13, 'aria-hidden': true })
            }),
            jsx(IconButton, {
              label: 'Move down',
              disabled: !canMoveDown,
              onClick: () => onMove(1),
              children: jsx(icons.ChevronDown, { size: 13, 'aria-hidden': true })
            })
          ] })
        : null
    ]
  })

  if (collapsed) {
    return jsxs('div', {
      style: { display: 'flex', flexDirection: 'column', gap: 3, padding: '8px 12px', borderBottom: DIVIDER },
      children: [
        header,
        summary
          ? jsx('span', {
              style: {
                fontSize: '0.66rem',
                color: MUTED,
                paddingLeft: 17,
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap'
              },
              children: summary
            })
          : null
      ]
    })
  }

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: 8, padding: '10px 12px', borderBottom: DIVIDER },
    children: [
      header,
      ...(provider.balances || []).map((balance, index) =>
        jsxs(
          'div',
          {
            style: { display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: 8 },
            children: [
              jsx('span', {
                style: { fontSize: '0.72rem', color: index === 0 ? SECONDARY : MUTED },
                children: balance.label
              }),
              jsx('span', {
                style: {
                  fontSize: index === 0 ? '0.84rem' : '0.72rem',
                  fontWeight: index === 0 ? 600 : 400,
                  color: index === 0 ? PRIMARY : SECONDARY,
                  fontVariantNumeric: 'tabular-nums',
                  whiteSpace: 'nowrap'
                },
                children: moneyText(balance.value, balance.unit)
              })
            ]
          },
          `${provider.id}-bal-${index}`
        )
      ),
      ...(provider.windows || []).map((win, index) =>
        jsx(WindowRow, { win, now }, `${provider.id}-win-${index}`)
      ),
      ...(provider.resets || []).map((reset, index) => {
        const when = reset.reset_at ? whenText(reset.reset_at, now, reset.verb, reset.past) : null
        return jsx(
          'span',
          {
            style: { fontSize: '0.66rem', color: MUTED },
            children: `${reset.label}: ${when || reset.detail || 'periodic'}`
          },
          `${provider.id}-reset-${index}`
        )
      }),
      ...(provider.events || []).map((event, index) => {
        const at = event.at ? Date.parse(event.at) : NaN
        const when = isFinite(at) ? relativeTime(at, now) : null
        const text = [event.label, event.detail].filter(Boolean).join(' ')
        return jsx(
          'span',
          {
            style: { fontSize: '0.66rem', color: SECONDARY },
            title: event.at || undefined,
            children: when ? `${text} · ${when}` : text
          },
          `${provider.id}-event-${index}`
        )
      }),
      ...(provider.manual_resets || []).map((manual, index) => {
        const count = typeof manual.count === 'number' ? manual.count : 0
        const noun = count === 1 ? manual.label || 'reset' : manual.plural || `${manual.label || 'reset'}s`
        return jsxs(
          'div',
          {
            style: {
              display: 'flex',
              flexDirection: 'column',
              gap: 2,
              padding: '5px 7px',
              borderRadius: 4,
              background: TINT
            },
            children: [
              jsx('span', {
                style: { fontSize: '0.72rem', fontWeight: 600, color: PRIMARY },
                children: `${count} ${noun}`
              }),
              manual.hint
                ? jsx('span', { style: { fontSize: '0.64rem', color: MUTED }, children: manual.hint })
                : null
            ]
          },
          `${provider.id}-manual-${index}`
        )
      }),
      ...(provider.notes || []).map((note, index) =>
        jsx('span', { style: { fontSize: '0.66rem', color: MUTED }, children: note }, `${provider.id}-note-${index}`)
      ),
      provider.error
        ? jsx('span', { style: { fontSize: '0.7rem', color: SECONDARY }, children: provider.error })
        : null,
      provider.hint
        ? jsx('span', { style: { fontSize: '0.66rem', color: MUTED }, children: provider.hint })
        : null,
      provider.id === OPENDESIGN_ID && provider.status !== 'ok'
        ? jsx(ConnectPanel, { ctx })
        : null,
      (provider.links || []).length
        ? jsx(LinkRow, { link: provider.links[0], onOpen })
        : null
    ]
  })
}

function UsagePane({ ctx }) {
  const client = useQueryClient()
  const now = useValue(nowAtom)
  const [editing, setEditing] = useState(false)
  const [savingOrder, setSavingOrder] = useState(false)
  const [collapsed, setCollapsed] = useState(() => {
    const stored = ctx.storage.get(COLLAPSED_KEY, [])
    return Array.isArray(stored) ? stored.filter(id => typeof id === 'string') : []
  })

  const usage = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => ctx.rest('/usage'),
    staleTime: 15000,
    refetchInterval: query => (query.state.data && query.state.data.refreshing ? REFRESH_POLL_MS : POLL_MS)
  })

  const refresh = useMutation({
    mutationFn: () => ctx.rest('/refresh', { method: 'POST' }),
    onSuccess: data => {
      haptic('tap')
      if (data) client.setQueryData(QUERY_KEY, data)
      client.invalidateQueries({ queryKey: QUERY_KEY })
    }
  })

  const open = url => {
    if (typeof url !== 'string' || !url.startsWith('https://')) return
    void ctx.os.openExternal(url)
  }

  const toggleCollapse = id => {
    setCollapsed(previous => {
      const next = previous.includes(id) ? previous.filter(item => item !== id) : [...previous, id]
      ctx.storage.set(COLLAPSED_KEY, next)
      return next
    })
  }

  const data = usage.data
  const providers = (data && Array.isArray(data.providers) && data.providers) || []
  const refreshing = Boolean((data && data.refreshing) || usage.isFetching || refresh.isPending)
  const updatedAt = data && data.refreshed_at ? Date.parse(data.refreshed_at) : NaN
  const updated = isFinite(updatedAt) ? relativeTime(updatedAt, now) : null

  const moveProvider = async (id, delta) => {
    const ids = providers.map(provider => provider.id)
    const from = ids.indexOf(id)
    const to = from + delta
    if (from < 0 || to < 0 || to >= ids.length) return
    const next = ids.slice()
    ;[next[from], next[to]] = [next[to], next[from]]
    const byId = new Map(providers.map(provider => [provider.id, provider]))
    const reordered = next.map(pid => byId.get(pid)).filter(Boolean)
    if (data) client.setQueryData(QUERY_KEY, { ...data, providers: reordered })
    setSavingOrder(true)
    try {
      const result = await ctx.rest('/order', { method: 'POST', body: { order: next } })
      if (!result || result.ok === false) throw new Error('order write refused')
      haptic('tap')
    } catch (err) {
      host.notify({ kind: 'error', message: 'Could not save the provider order.' })
      client.invalidateQueries({ queryKey: QUERY_KEY })
    } finally {
      setSavingOrder(false)
    }
  }

  let body
  if (usage.isLoading && !data) {
    body = jsxs('div', {
      style: { display: 'flex', alignItems: 'center', gap: 8, padding: 16, color: MUTED, fontSize: '0.75rem' },
      children: [jsx(GlyphSpinner, { ariaLabel: 'Reading providers' }), 'Reading providers…']
    })
  } else if (usage.isError && !data) {
    body = jsxs('div', {
      style: { display: 'flex', flexDirection: 'column', gap: 6, padding: 16 },
      children: [
        jsx('span', { style: { fontSize: '0.8rem', fontWeight: 600, color: PRIMARY }, children: 'Quota is unavailable' }),
        jsx('span', { style: { fontSize: '0.7rem', color: MUTED }, children: 'The plugin backend did not answer. Check that the plugin is enabled and the gateway restarted.' })
      ]
    })
  } else if (!providers.length) {
    body = data && data.refreshed_at
      ? jsx(EmptyState, {
          title: 'No configured providers',
          description: 'Configure a provider in Hermes, then refresh.'
        })
      : jsxs('div', {
          style: { display: 'flex', alignItems: 'center', gap: 8, padding: 16, color: MUTED, fontSize: '0.75rem' },
          children: [jsx(GlyphSpinner, { ariaLabel: 'Reading providers' }), 'Reading providers…']
        })
  } else {
    body = jsxs('div', { style: { display: 'flex', flexDirection: 'column' }, children: [
      editing
        ? jsx('div', {
            style: { padding: '5px 12px', fontSize: '0.64rem', color: MUTED, borderBottom: DIVIDER },
            children: 'Use the arrows to reorder providers. The order is saved to this plugin’s settings.'
          })
        : null,
      ...providers.map((provider, index) =>
        jsx(ProviderCard, {
          provider,
          now,
          onOpen: open,
          ctx,
          collapsed: collapsed.includes(provider.id),
          onToggleCollapse: () => toggleCollapse(provider.id),
          editing,
          canMoveUp: index > 0,
          canMoveDown: index < providers.length - 1,
          onMove: delta => void moveProvider(provider.id, delta)
        }, provider.id || provider.name)
      )
    ] })
  }

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 },
    children: [
      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          gap: 2,
          padding: '8px 12px',
          borderBottom: DIVIDER,
          flex: '0 0 auto'
        },
        children: [
          jsxs('div', {
            style: { display: 'flex', flexDirection: 'column', gap: 1, minWidth: 0, flex: '1 1 auto' },
            children: [
              jsx('span', { style: { fontSize: '0.78rem', fontWeight: 600, color: PRIMARY }, children: 'AI quota' }),
              jsx('span', {
                style: { fontSize: '0.64rem', color: MUTED },
                children: updated
                  ? `Updated ${updated}${data && data.stale ? ' · stale' : ''}`
                  : refreshing
                    ? 'Reading providers…'
                    : 'Not read yet'
              })
            ]
          }),
          providers.length > 1
            ? jsx(IconButton, {
                label: editing ? 'Done reordering' : 'Reorder providers',
                disabled: savingOrder,
                onClick: () => setEditing(value => !value),
                children: jsx(editing ? icons.Check : icons.Pencil, { size: 14, 'aria-hidden': true })
              })
            : null,
          jsx(IconButton, {
            label: 'Refresh now',
            disabled: Boolean(refresh.isPending),
            onClick: () => refresh.mutate(),
            children: refreshing
              ? jsx(GlyphSpinner, { ariaLabel: 'Refreshing' })
              : jsx(icons.RefreshCw, { size: 14, 'aria-hidden': true })
          })
        ]
      }),
      jsx(ScrollArea, { className: 'min-h-0 flex-1', children: body }),
      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 8,
          padding: '6px 12px',
          borderTop: DIVIDER,
          fontSize: '0.62rem',
          color: MUTED,
          flex: '0 0 auto'
        },
        children: [
          jsx('span', { children: 'Read-only · nothing is spent or redeemed' }),
          jsx('span', { children: `v${VERSION}` })
        ]
      })
    ]
  })
}

/** Map a Hermes provider slug (e.g. `custom:open-design.ai`, `venice`) to a quota card id. */
function quotaIdFor(provider, providers) {
  const slug = String(provider || '').trim().toLowerCase()
  if (!slug) return null
  if (providers.some(item => item.id === slug)) return slug
  if (slug.includes('open-design') || slug.includes('open_design')) return OPENDESIGN_ID
  if (slug.includes('antigravity')) return 'google-antigravity'
  if (slug.includes('opencode-go') || slug.includes('opencode_go')) return 'opencode-go'
  if (slug.includes('opencode-zen') || slug.includes('opencode_zen')) return 'opencode-zen'
  if (slug.includes('codex')) return 'openai-codex'
  if (slug.includes('venice')) return 'venice'
  if (slug.includes('openrouter')) return 'openrouter'
  if (slug.includes('nous')) return 'nous'
  return null
}

/** The single figure a chip shows: the tightest window, else the first balance, else the status. */
function providerFigure(provider) {
  let worst = null
  for (const win of provider.windows || []) {
    if (typeof win.remaining_percent !== 'number') continue
    if (!worst || win.remaining_percent < worst.remaining_percent) worst = win
  }
  if (worst) {
    const label = String(worst.label || '').trim()
    const pct = `${Math.round(worst.remaining_percent)}%`
    return label && label.length <= 8 ? `${label} ${pct}` : pct
  }
  const balance = (provider.balances || [])[0]
  if (balance) {
    const text = moneyText(balance.value, balance.unit)
    if (text) return text
  }
  if (provider.status === 'needs_setup') return 'needs setup'
  if (provider.status === 'error') return 'error'
  return ''
}

function providerTooltip(provider) {
  const lines = [provider.plan ? `${provider.name} · ${provider.plan}` : provider.name]
  for (const win of provider.windows || []) {
    if (typeof win.remaining_percent === 'number') lines.push(`${win.label}: ${Math.round(win.remaining_percent)}% left`)
  }
  for (const balance of provider.balances || []) {
    const text = moneyText(balance.value, balance.unit)
    if (text) lines.push(`${balance.label}: ${text}`)
  }
  if (provider.status !== 'ok' && provider.hint) lines.push(provider.hint)
  return `${lines.join(' · ')} — click to open the Quota sidebar`
}

/** A coin glyph for the status bar chip (the app's icon set has no coin). */
function CoinIcon({ size = 12 }) {
  return jsxs('svg', {
    width: size,
    height: size,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 2,
    strokeLinecap: 'round',
    strokeLinejoin: 'round',
    'aria-hidden': true,
    className: 'shrink-0',
    children: [
      jsx('circle', { cx: 12, cy: 12, r: 9 }, 'coin'),
      jsx('path', { d: 'M14.6 9.1a2.7 2.7 0 0 0-2.4-1.3c-1.6 0-2.7.9-2.7 2.1 0 2.9 5.2 1.4 5.2 4.2 0 1.2-1.1 2.1-2.7 2.1a2.8 2.8 0 0 1-2.5-1.4' }, 'curve'),
      jsx('path', { d: 'M12 6.5v11' }, 'stem')
    ]
  })
}

function usesWorkspacePane() {
  try {
    return typeof host.openWorkspace === 'function' && document.documentElement.dataset.shell === 'portal'
  } catch (err) {
    return false
  }
}

/** Open or re-front the Quota pane. Closing it must never disable the plugin. */
function showQuotaPane(ctx) {
  if (usesWorkspacePane()) {
    try {
      ctx.storage.set(PANE_CLOSED_KEY, false)
    } catch (err) {
      /* storage is best-effort */
    }
    if (quotaWorkspaceCloser) {
      if (typeof host.revealPane === 'function') host.revealPane(WORKSPACE_PANE_ID)
      return
    }
    quotaWorkspaceCloser = host.openWorkspace(WORKSPACE_KEY, {
      title: 'Quota',
      minWidth: '260px',
      surface: 'tool-panel',
      render: () => jsx(UsagePane, { ctx }),
      onClose: () => {
        quotaWorkspaceCloser = null
        if (!quotaClosingForDispose) {
          try {
            ctx.storage.set(PANE_CLOSED_KEY, true)
          } catch (err) {
            /* storage is best-effort */
          }
        }
      }
    })
    return
  }
  if (typeof host.revealPane === 'function') host.revealPane(PANE_ID)
  else if (typeof ctx.runAction === 'function') void ctx.runAction('view.toggleRightSidebar')
}

/** Status-bar chip: cycles through providers' remaining quota, opening the Quota pane on click. */
function QuotaChip({ ctx }) {
  const sessionId = useValue(host.state.focusedSessionId)
  const model = useValue(host.state.model)
  const usage = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => ctx.rest('/usage'),
    staleTime: 15000,
    refetchInterval: POLL_MS
  })
  const current = useQuery({
    queryKey: [ID, 'current-provider', sessionId || '', model || ''],
    queryFn: () => host.request('model.options', sessionId ? { session_id: sessionId } : {}),
    staleTime: 30000,
    refetchInterval: 60000
  })
  const config = useQuery({
    queryKey: [ID, 'settings'],
    queryFn: () => ctx.rest('/settings'),
    staleTime: 15000,
    refetchInterval: 60000
  })

  const providers = (usage.data && Array.isArray(usage.data.providers) && usage.data.providers) || []
  const rawCycle =
    config.data && config.data.settings ? Number(config.data.settings.chip_cycle_seconds) : NaN
  const cycleSeconds = Number.isFinite(rawCycle)
    ? Math.max(0, Math.min(3600, Math.round(rawCycle)))
    : CHIP_CYCLE_DEFAULT
  const cycling = cycleSeconds > 0 && providers.length > 0
  const [cycleIndex, setCycleIndex] = useState(0)

  useEffect(() => {
    if (!cycling || providers.length < 2) return undefined
    const timer = setInterval(
      () => setCycleIndex(index => (index + 1) % providers.length),
      cycleSeconds * 1000
    )
    return () => clearInterval(timer)
  }, [cycling, cycleSeconds, providers.length])

  const slug = current.data && current.data.provider
  const quotaId = quotaIdFor(slug, providers)
  const currentProvider = quotaId ? providers.find(item => item.id === quotaId) : null
  const provider = cycling ? providers[cycleIndex % providers.length] : currentProvider
  if (!provider) return null

  const figure = providerFigure(provider)
  const short = CHIP_SHORT_NAMES[provider.id] || provider.name
  const label = [short, figure].filter(Boolean).join(' ')
  const tipText =
    cycling && providers.length > 1
      ? `${providerTooltip(provider)} · switching every ${cycleSeconds}s`
      : providerTooltip(provider)
  const open = () => {
    haptic('tap')
    showQuotaPane(ctx)
  }

  return jsx(Tip, {
    label: tipText,
    children: jsxs('button', {
      type: 'button',
      'aria-label': `Quota for ${provider.name}: ${figure || 'no reading'}. Open the Quota sidebar.`,
      onClick: open,
      className:
        'inline-flex h-full items-center gap-1 rounded-none px-1.5 text-[0.6875rem] tabular-nums transition-colors text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground',
      children: [
        jsx(CoinIcon, { size: 12 }),
        jsx('span', { children: label })
      ]
    })
  })
}

/** Settings ▸ Plugins ▸ Hermes Quota Sidebar: providers, refresh, renewals, credentials. */

const NUMERIC_FIELDS = {
  refresh_seconds: {
    label: 'Refresh usage',
    hint: 'How often Hermes checks providers for updated usage.',
    min: 60,
    max: 3600,
    fallback: 300,
    unit: 'sec'
  },
  chip_cycle_seconds: {
    label: 'Rotate status bar providers',
    hint: "Seconds per provider. Set to 0 to show only the active chat's provider.",
    min: 0,
    max: 3600,
    fallback: CHIP_CYCLE_DEFAULT,
    unit: 'sec'
  },
  venice_rollover_day: { label: 'Venice AI', min: 0, max: 31, fallback: 0 },
  opendesign_rollover_day: { label: 'OpenDesign', min: 0, max: 31, fallback: 0 }
}

const SECRET_GROUPS = [
  {
    title: 'OpenDesign',
    note: 'Use Connect OpenDesign in the Quota pane, or enter a control key or console cookie here.',
    keys: ['opendesign_control_key', 'opendesign_cookie']
  },
  {
    title: 'OpenCode',
    note: 'Zen needs the console cookie to show its balance.',
    keys: ['opencode_console_cookie', 'opencode_go_api_key', 'opencode_zen_api_key']
  },
  {
    title: 'Venice AI',
    note: null,
    keys: ['venice_api_key']
  }
]

const SECRET_SHARED_NOTES = {
  venice_api_key: 'Also used by Hermes’ Venice provider.',
  opencode_go_api_key: 'Also used by Hermes’ OpenCode Go provider.'
}

const INPUT_STYLE = {
  height: 32,
  borderRadius: 6,
  border: '1px solid var(--ui-stroke-tertiary)',
  background: 'transparent',
  color: PRIMARY,
  padding: '0 8px',
  fontSize: '0.8rem',
  fontVariantNumeric: 'tabular-nums',
  boxSizing: 'border-box'
}

function storedNumber(settings, key) {
  const def = NUMERIC_FIELDS[key]
  const raw = settings ? settings[key] : undefined
  if (raw === undefined || raw === null || raw === '') return def.fallback
  const value = Number(raw)
  return Number.isFinite(value) ? value : def.fallback
}

function SectionTitle({ title, note, aside }) {
  return jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 3 }, children: [
    jsxs('div', {
      style: { display: 'flex', alignItems: 'baseline', gap: 10, justifyContent: 'space-between' },
      children: [
        jsx('span', { style: { fontSize: '0.9rem', fontWeight: 600, color: PRIMARY }, children: title }),
        aside || null
      ]
    }),
    note ? jsx('span', { style: { fontSize: '0.75rem', lineHeight: 1.4, color: SECONDARY }, children: note }) : null
  ] })
}

function SectionStatus({ saving, note }) {
  return jsx('span', {
    'aria-live': 'polite',
    style: { display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: '0.72rem', color: MUTED },
    children: saving
      ? 'Saving…'
      : note
        ? note.kind === 'error'
          ? jsx(Badge, { variant: 'warn', size: 'xs', children: note.text })
          : jsx('span', { children: note.text })
        : null
  })
}

function NumericSettingRow({ inputId, label, hint, value, min, max, unit, error, disabled, onChange, onCommit, onRevert }) {
  return jsxs('div', {
    style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: 16, alignItems: 'center' },
    children: [
      jsxs('label', {
        htmlFor: inputId,
        style: { display: 'flex', flexDirection: 'column', gap: 3, minWidth: 0 },
        children: [
          jsx('span', { style: { fontSize: '0.8rem', fontWeight: 500, color: PRIMARY }, children: label }),
          hint ? jsx('span', { style: { fontSize: '0.75rem', lineHeight: 1.4, color: SECONDARY }, children: hint }) : null,
          error ? jsx('span', { role: 'alert', style: { fontSize: '0.72rem', color: 'var(--ui-danger)' }, children: error }) : null
        ]
      }),
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: 6, justifySelf: 'end' },
        children: [
          jsx('input', {
            id: inputId,
            type: 'number',
            min,
            max,
            step: 1,
            inputMode: 'numeric',
            disabled: Boolean(disabled),
            value,
            'aria-invalid': error ? 'true' : undefined,
            onChange: event => onChange(event.target.value),
            onBlur: () => onCommit(),
            onKeyDown: event => {
              if (event.key === 'Enter') {
                event.preventDefault()
                onCommit()
                event.currentTarget.blur()
              } else if (event.key === 'Escape') {
                event.preventDefault()
                onRevert()
              }
            },
            style: { ...INPUT_STYLE, width: 88, textAlign: 'right' }
          }),
          jsx('span', { style: { fontSize: '0.72rem', color: MUTED, width: 24 }, children: unit || '' })
        ]
      })
    ]
  })
}

function PluginSettings({ ctx }) {
  const client = useQueryClient()
  const usage = useQuery({
    queryKey: [ID, 'order-editor'],
    queryFn: () => ctx.rest('/usage?include_hidden=1'),
    staleTime: 15000
  })
  const config = useQuery({
    queryKey: [ID, 'settings'],
    queryFn: () => ctx.rest('/settings'),
    staleTime: 5000
  })

  const [order, setOrder] = useState(null)
  const [dragId, setDragId] = useState(null)
  const [dropTarget, setDropTarget] = useState(null)
  const [providersSaving, setProvidersSaving] = useState(false)
  const [providerNote, setProviderNote] = useState(null)
  const [hiddenList, setHiddenList] = useState(null)

  const [savedNums, setSavedNums] = useState(null)
  const [draftNums, setDraftNums] = useState(null)
  const [numErrors, setNumErrors] = useState({})
  const [numSavingKey, setNumSavingKey] = useState(null)
  const [numNote, setNumNote] = useState(null)

  const [editingSecret, setEditingSecret] = useState(null)
  const [secretDraft, setSecretDraft] = useState('')
  const [clearingSecret, setClearingSecret] = useState(null)
  const [secretsSaving, setSecretsSaving] = useState(false)
  const [secretsNote, setSecretsNote] = useState(null)
  const [helpOpen, setHelpOpen] = useState({})

  const initializedRef = useRef(false)
  const pendingNumsRef = useRef({})
  const saveQueueRef = useRef(Promise.resolve())
  const noteTimersRef = useRef({})

  useEffect(() => () => {
    Object.values(noteTimersRef.current).forEach(clearTimeout)
  }, [])

  const configData = config.data
  const configUnavailable = Boolean(config.isError) && !configData
  const storedSettings = (configData && configData.settings) || null

  const setTimedNote = (slot, setter, value) => {
    setter(value)
    const timers = noteTimersRef.current
    if (timers[slot]) clearTimeout(timers[slot])
    if (value && value.kind === 'ok') {
      timers[slot] = setTimeout(() => setter(current => (current === value ? null : current)), 2500)
    }
  }

  useEffect(() => {
    if (!storedSettings || initializedRef.current) return
    initializedRef.current = true
    const nums = {}
    for (const key of Object.keys(NUMERIC_FIELDS)) nums[key] = storedNumber(storedSettings, key)
    setSavedNums(nums)
    const drafts = {}
    for (const key of Object.keys(nums)) drafts[key] = String(nums[key])
    setDraftNums(drafts)
    setHiddenList(Array.isArray(storedSettings.hidden_providers) ? storedSettings.hidden_providers.slice() : [])
  }, [storedSettings])

  const data = usage.data
  const providers = (data && Array.isArray(data.providers) && data.providers) || []
  const byId = new Map(providers.map(provider => [provider.id, provider]))
  const rows = []
  const seen = new Set()
  for (const id of order || []) {
    const provider = byId.get(id)
    if (provider && !seen.has(id)) {
      rows.push(provider)
      seen.add(id)
    }
  }
  for (const provider of providers) {
    if (!seen.has(provider.id)) rows.push(provider)
  }

  const fallbackHidden = data && Array.isArray(data.hidden) ? data.hidden : []
  const currentHidden = hiddenList || fallbackHidden
  const hiddenSet = new Set(currentHidden)
  const shownCount = rows.filter(provider => !hiddenSet.has(provider.id)).length

  const commitOrder = async nextIds => {
    const previous = order
    setOrder(nextIds)
    setProvidersSaving(true)
    setProviderNote(null)
    try {
      const result = await ctx.rest('/order', { method: 'POST', body: { order: nextIds } })
      if (!result || result.ok === false) throw new Error('order write refused')
      if (Array.isArray(result.order)) setOrder(result.order)
      haptic('tap')
      setTimedNote('providers', setProviderNote, { kind: 'ok', text: 'Saved' })
      client.invalidateQueries({ queryKey: QUERY_KEY })
      client.invalidateQueries({ queryKey: [ID, 'order-editor'] })
    } catch (err) {
      setOrder(previous)
      setTimedNote('providers', setProviderNote, { kind: 'error', text: 'Couldn’t save provider order. Try again.' })
    } finally {
      setProvidersSaving(false)
    }
  }

  const toggleHidden = async (id, show) => {
    const next = show
      ? currentHidden.filter(item => item !== id)
      : currentHidden.includes(id)
        ? currentHidden.slice()
        : [...currentHidden, id]
    setHiddenList(next)
    setProvidersSaving(true)
    setProviderNote(null)
    try {
      const result = await ctx.rest('/settings', { method: 'POST', body: { values: { hidden_providers: next } } })
      if (!result || result.ok === false) throw new Error('visibility write refused')
      if (result.settings && Array.isArray(result.settings.hidden_providers)) setHiddenList(result.settings.hidden_providers)
      haptic('tap')
      setTimedNote('providers', setProviderNote, { kind: 'ok', text: 'Saved' })
      client.invalidateQueries({ queryKey: QUERY_KEY })
      client.invalidateQueries({ queryKey: [ID, 'order-editor'] })
      client.invalidateQueries({ queryKey: [ID, 'settings'] })
    } catch (err) {
      setHiddenList(currentHidden)
      setTimedNote('providers', setProviderNote, { kind: 'error', text: 'Couldn’t save visibility. Try again.' })
    } finally {
      setProvidersSaving(false)
    }
  }

  const move = (id, delta) => {
    const ids = rows.map(provider => provider.id)
    const from = ids.indexOf(id)
    const to = from + delta
    if (from < 0 || to < 0 || to >= ids.length) return
    ;[ids[from], ids[to]] = [ids[to], ids[from]]
    void commitOrder(ids)
  }

  const dropOn = targetId => {
    const dragged = dragId
    setDragId(null)
    setDropTarget(null)
    if (!dragged || dragged === targetId) return
    const ids = rows.map(provider => provider.id)
    const from = ids.indexOf(dragged)
    const target = ids.indexOf(targetId)
    if (from < 0 || target < 0) return
    const next = ids.filter(id => id !== dragged)
    const insertAt = from < target ? next.indexOf(targetId) + 1 : next.indexOf(targetId)
    next.splice(insertAt, 0, dragged)
    void commitOrder(next)
  }

  const clearNumError = key => {
    setNumErrors(prev => {
      if (!(key in prev)) return prev
      const next = { ...prev }
      delete next[key]
      return next
    })
  }

  const changeNumber = (key, value) => {
    setDraftNums(prev => (prev ? { ...prev, [key]: value } : prev))
    clearNumError(key)
  }

  const revertNumber = key => {
    if (!savedNums) return
    setDraftNums(prev => (prev ? { ...prev, [key]: String(savedNums[key]) } : prev))
    clearNumError(key)
  }

  const commitNumber = key => {
    const def = NUMERIC_FIELDS[key]
    if (!savedNums || !draftNums) return
    const raw = String(draftNums[key] === undefined || draftNums[key] === null ? '' : draftNums[key]).trim()
    if (raw === '') {
      setNumErrors(prev => ({ ...prev, [key]: `Enter a number between ${def.min} and ${def.max}.` }))
      return
    }
    const value = Number(raw)
    if (!Number.isFinite(value) || !Number.isInteger(value)) {
      setNumErrors(prev => ({ ...prev, [key]: 'Enter a whole number.' }))
      return
    }
    if (value < def.min || value > def.max) {
      setNumErrors(prev => ({ ...prev, [key]: `Enter a number between ${def.min} and ${def.max}.` }))
      return
    }
    clearNumError(key)
    if (value === savedNums[key]) {
      setDraftNums(prev => (prev ? { ...prev, [key]: String(savedNums[key]) } : prev))
      return
    }
    if (pendingNumsRef.current[key] === value) return
    pendingNumsRef.current[key] = value
    setNumSavingKey(key)
    setNumNote(null)
    saveQueueRef.current = saveQueueRef.current.catch(() => {}).then(async () => {
      try {
        const result = await ctx.rest('/settings', { method: 'POST', body: { values: { [key]: value } } })
        if (!result || result.ok === false) throw new Error('settings write refused')
        const canonical =
          result.settings && typeof result.settings[key] === 'number' ? result.settings[key] : value
        haptic('tap')
        setSavedNums(prev => (prev ? { ...prev, [key]: canonical } : prev))
        setDraftNums(prev => {
          if (!prev) return prev
          const draft = String(prev[key] === undefined || prev[key] === null ? '' : prev[key]).trim()
          return draft === raw ? { ...prev, [key]: String(canonical) } : prev
        })
        clearNumError(key)
        setTimedNote('numbers', setNumNote, { key, kind: 'ok', text: 'Saved' })
        client.invalidateQueries({ queryKey: [ID, 'settings'] })
        client.invalidateQueries({ queryKey: QUERY_KEY })
        client.invalidateQueries({ queryKey: [ID, 'order-editor'] })
      } catch (err) {
        setNumErrors(prev => ({ ...prev, [key]: 'Couldn’t save this value. Try again.' }))
      } finally {
        if (pendingNumsRef.current[key] === value) delete pendingNumsRef.current[key]
        setNumSavingKey(prev => (prev === key ? null : prev))
      }
    })
  }

  const startSecretEdit = key => {
    setEditingSecret(key)
    setSecretDraft('')
    setClearingSecret(null)
    setSecretsNote(null)
  }

  const cancelSecretEdit = () => {
    setEditingSecret(null)
    setSecretDraft('')
  }

  const saveSecret = async () => {
    const key = editingSecret
    const text = String(secretDraft || '').trim()
    if (!key || !text) return
    setSecretsSaving(true)
    setSecretsNote(null)
    try {
      const result = await ctx.rest('/settings/secrets', { method: 'POST', body: { set: { [key]: text } } })
      if (!result || !result.ok) throw new Error('secret write refused')
      setEditingSecret(null)
      setSecretDraft('')
      haptic('tap')
      setTimedNote('secrets', setSecretsNote, { kind: 'ok', text: 'Saved — the panel refreshes with the new credentials.' })
      client.invalidateQueries({ queryKey: [ID, 'settings'] })
      client.invalidateQueries({ queryKey: QUERY_KEY })
    } catch (err) {
      setTimedNote('secrets', setSecretsNote, { kind: 'error', text: 'Could not save the credential.' })
    } finally {
      setSecretsSaving(false)
    }
  }

  const startSecretClear = key => {
    setClearingSecret(key)
    setEditingSecret(null)
    setSecretDraft('')
    setSecretsNote(null)
  }

  const confirmSecretClear = async () => {
    const key = clearingSecret
    if (!key) return
    setSecretsSaving(true)
    setSecretsNote(null)
    try {
      const result = await ctx.rest('/settings/secrets', { method: 'POST', body: { clear: [key] } })
      if (!result || !result.ok) throw new Error('secret clear refused')
      setClearingSecret(null)
      setTimedNote('secrets', setSecretsNote, { kind: 'ok', text: 'Removed.' })
      client.invalidateQueries({ queryKey: [ID, 'settings'] })
      client.invalidateQueries({ queryKey: QUERY_KEY })
    } catch (err) {
      setTimedNote('secrets', setSecretsNote, { kind: 'error', text: 'Could not clear the credential.' })
    } finally {
      setSecretsSaving(false)
    }
  }

  const sectionStyle = { display: 'flex', flexDirection: 'column', gap: 10 }
  const dividedStyle = { ...sectionStyle, paddingTop: 16, borderTop: DIVIDER }

  const numAsideFor = keys => {
    const saving = Boolean(numSavingKey) && keys.includes(numSavingKey)
    const note = numNote && keys.includes(numNote.key) ? numNote : null
    return jsx(SectionStatus, { saving, note })
  }

  const secrets = (configData && Array.isArray(configData.secrets) && configData.secrets) || []
  const secretByKey = new Map(secrets.map(field => [field.key, field]))
  const providersLoading = usage.isLoading && !data
  const providersError = Boolean(usage.isError) && !data

  return jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 24, maxWidth: 600 }, children: [
    jsx('div', {
      style: { fontSize: '0.72rem', color: MUTED, marginBottom: -10 },
      children: 'Changes save automatically, except credentials.'
    }),

    // ---- Providers --------------------------------------------------------
    jsxs('div', { style: sectionStyle, children: [
      jsx(SectionTitle, {
        title: 'Providers',
        note: 'Choose which providers appear in the Quota pane and status bar. Drag to reorder.',
        aside: jsxs('span', {
          style: { display: 'inline-flex', alignItems: 'center', gap: 8, whiteSpace: 'nowrap' },
          children: [
            jsx('span', {
              style: { fontSize: '0.72rem', color: MUTED },
              children: rows.length ? `${shownCount} of ${rows.length} shown` : ''
            }),
            jsx(SectionStatus, { saving: providersSaving, note: providerNote })
          ]
        })
      }),
      providersLoading
        ? jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: 8, color: MUTED, fontSize: '0.76rem' },
            children: [jsx(GlyphSpinner, { ariaLabel: 'Reading providers' }), 'Reading providers…']
          })
        : providersError
          ? jsx('div', {
              style: { fontSize: '0.75rem', lineHeight: 1.4, color: SECONDARY },
              children: 'Could not read the detected providers. Check that the plugin is enabled and the gateway restarted.'
            })
          : rows.length
            ? jsx('div', {
                style: {
                  display: 'flex',
                  flexDirection: 'column',
                  borderRadius: 6,
                  border: DIVIDER,
                  overflow: 'hidden',
                  marginTop: 2
                },
                children: rows.map((provider, index) => {
                  const isHidden = hiddenSet.has(provider.id)
                  const isDrop = provider.id === dropTarget
                  return jsxs('div', {
                    onDragOver: event => {
                      if (!dragId || dragId === provider.id) return
                      event.preventDefault()
                      try {
                        event.dataTransfer.dropEffect = 'move'
                      } catch (err) {
                        /* ignore */
                      }
                      if (dropTarget !== provider.id) setDropTarget(provider.id)
                    },
                    onDrop: event => {
                      event.preventDefault()
                      dropOn(provider.id)
                    },
                    style: {
                      display: 'flex',
                      alignItems: 'center',
                      gap: 8,
                      padding: '8px 12px',
                      minHeight: 40,
                      boxSizing: 'border-box',
                      background: isDrop ? TINT : 'transparent',
                      borderTop: index === 0 ? 'none' : DIVIDER,
                      outline: isDrop ? `1px dashed ${ACCENT}` : 'none',
                      outlineOffset: -1,
                      opacity: dragId === provider.id ? 0.5 : 1
                    },
                    children: [
                      jsxs('div', {
                        draggable: !providersSaving,
                        onDragStart: event => {
                          setDragId(provider.id)
                          try {
                            event.dataTransfer.setData('text/plain', provider.id)
                            event.dataTransfer.effectAllowed = 'move'
                          } catch (err) {
                            /* some engines restrict dataTransfer */
                          }
                        },
                        onDragEnd: () => {
                          setDragId(null)
                          setDropTarget(null)
                        },
                        style: {
                          display: 'flex',
                          alignItems: 'center',
                          gap: 8,
                          flex: '1 1 auto',
                          minWidth: 0,
                          cursor: providersSaving ? 'default' : 'grab',
                          userSelect: 'none'
                        },
                        children: [
                          jsx(icons.MoreVertical, { size: 13, 'aria-hidden': true, style: { color: MUTED } }),
                          jsx('span', {
                            style: {
                              flex: '1 1 auto',
                              minWidth: 0,
                              fontSize: '0.8rem',
                              fontWeight: 500,
                              color: isHidden ? SECONDARY : PRIMARY,
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                              whiteSpace: 'nowrap'
                            },
                            title: provider.name,
                            children: provider.name
                          }),
                          provider.plan ? jsx(Badge, { variant: 'muted', size: 'xs', children: provider.plan }) : null
                        ]
                      }, 'drag'),
                      jsx(Button, {
                        variant: 'ghost',
                        size: 'xs',
                        disabled: index === 0 || providersSaving,
                        'aria-label': `Move ${provider.name} up`,
                        title: 'Move up',
                        onClick: () => move(provider.id, -1),
                        children: jsx(icons.ChevronUp, { size: 12, 'aria-hidden': true })
                      }, 'up'),
                      jsx(Button, {
                        variant: 'ghost',
                        size: 'xs',
                        disabled: index >= rows.length - 1 || providersSaving,
                        'aria-label': `Move ${provider.name} down`,
                        title: 'Move down',
                        onClick: () => move(provider.id, 1),
                        children: jsx(icons.ChevronDown, { size: 12, 'aria-hidden': true })
                      }, 'down'),
                      jsxs('label', {
                        style: {
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 4,
                          fontSize: '0.74rem',
                          color: SECONDARY,
                          cursor: providersSaving ? 'default' : 'pointer',
                          whiteSpace: 'nowrap'
                        },
                        children: [
                          jsx('input', {
                            type: 'checkbox',
                            checked: !isHidden,
                            disabled: providersSaving,
                            'aria-label': `Show ${provider.name}`,
                            onChange: event => void toggleHidden(provider.id, event.target.checked)
                          }),
                          jsx('span', { children: 'Show' })
                        ]
                      }, 'show')
                    ]
                  }, provider.id)
                })
              })
            : jsx('div', {
                style: { fontSize: '0.76rem', color: MUTED },
                children: 'No providers detected yet. Configure a provider in Hermes, then come back.'
              })
    ] }),

    // ---- Refresh & status bar --------------------------------------------
    jsxs('div', { style: dividedStyle, children: [
      jsx(SectionTitle, {
        title: 'Refresh & status bar',
        note: 'These controls decide when usage is fetched and what the status bar chip displays.',
        aside: numAsideFor(['refresh_seconds', 'chip_cycle_seconds'])
      }),
      !draftNums || !savedNums
        ? configUnavailable
          ? jsx('div', {
              style: { fontSize: '0.74rem', lineHeight: 1.4, color: SECONDARY },
              children: 'Settings are unavailable right now. Restart the gateway so the plugin backend reloads, then reopen this page.'
            })
          : jsxs('div', {
              style: { display: 'flex', alignItems: 'center', gap: 8, color: MUTED, fontSize: '0.76rem' },
              children: [jsx(GlyphSpinner, { ariaLabel: 'Loading settings' }), 'Loading settings…']
            })
        : jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 14 }, children: [
            jsx(NumericSettingRow, {
              inputId: 'quota-set-refresh_seconds',
              label: NUMERIC_FIELDS.refresh_seconds.label,
              hint: NUMERIC_FIELDS.refresh_seconds.hint,
              value: draftNums.refresh_seconds,
              min: NUMERIC_FIELDS.refresh_seconds.min,
              max: NUMERIC_FIELDS.refresh_seconds.max,
              unit: NUMERIC_FIELDS.refresh_seconds.unit,
              error: numErrors.refresh_seconds,
              disabled: numSavingKey === 'refresh_seconds',
              onChange: value => changeNumber('refresh_seconds', value),
              onCommit: () => commitNumber('refresh_seconds'),
              onRevert: () => revertNumber('refresh_seconds')
            }),
            jsx(NumericSettingRow, {
              inputId: 'quota-set-chip_cycle_seconds',
              label: NUMERIC_FIELDS.chip_cycle_seconds.label,
              hint: NUMERIC_FIELDS.chip_cycle_seconds.hint,
              value: draftNums.chip_cycle_seconds,
              min: NUMERIC_FIELDS.chip_cycle_seconds.min,
              max: NUMERIC_FIELDS.chip_cycle_seconds.max,
              unit: NUMERIC_FIELDS.chip_cycle_seconds.unit,
              error: numErrors.chip_cycle_seconds,
              disabled: numSavingKey === 'chip_cycle_seconds',
              onChange: value => changeNumber('chip_cycle_seconds', value),
              onCommit: () => commitNumber('chip_cycle_seconds'),
              onRevert: () => revertNumber('chip_cycle_seconds')
            })
          ] })
    ] }),

    // ---- Monthly renewals -------------------------------------------------
    jsxs('div', { style: dividedStyle, children: [
      jsx(SectionTitle, {
        title: 'Monthly renewals',
        note: 'Show the next renewal in the Quota pane. Enter the day of the month (1–31, UTC), or 0 to turn it off.',
        aside: numAsideFor(['venice_rollover_day', 'opendesign_rollover_day'])
      }),
      !draftNums || !savedNums
        ? configUnavailable
          ? jsx('div', {
              style: { fontSize: '0.74rem', lineHeight: 1.4, color: SECONDARY },
              children: 'Settings are unavailable right now. Restart the gateway so the plugin backend reloads, then reopen this page.'
            })
          : jsxs('div', {
              style: { display: 'flex', alignItems: 'center', gap: 8, color: MUTED, fontSize: '0.76rem' },
              children: [jsx(GlyphSpinner, { ariaLabel: 'Loading settings' }), 'Loading settings…']
            })
        : jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 14 }, children: [
            jsx(NumericSettingRow, {
              inputId: 'quota-set-venice_rollover_day',
              label: NUMERIC_FIELDS.venice_rollover_day.label,
              value: draftNums.venice_rollover_day,
              min: NUMERIC_FIELDS.venice_rollover_day.min,
              max: NUMERIC_FIELDS.venice_rollover_day.max,
              error: numErrors.venice_rollover_day,
              disabled: numSavingKey === 'venice_rollover_day',
              onChange: value => changeNumber('venice_rollover_day', value),
              onCommit: () => commitNumber('venice_rollover_day'),
              onRevert: () => revertNumber('venice_rollover_day')
            }),
            jsx(NumericSettingRow, {
              inputId: 'quota-set-opendesign_rollover_day',
              label: NUMERIC_FIELDS.opendesign_rollover_day.label,
              value: draftNums.opendesign_rollover_day,
              min: NUMERIC_FIELDS.opendesign_rollover_day.min,
              max: NUMERIC_FIELDS.opendesign_rollover_day.max,
              error: numErrors.opendesign_rollover_day,
              disabled: numSavingKey === 'opendesign_rollover_day',
              onChange: value => changeNumber('opendesign_rollover_day', value),
              onCommit: () => commitNumber('opendesign_rollover_day'),
              onRevert: () => revertNumber('opendesign_rollover_day')
            })
          ] })
    ] }),

    // ---- Credentials ------------------------------------------------------
    jsxs('div', { style: dividedStyle, children: [
      jsx(SectionTitle, {
        title: 'Credentials',
        note: 'Saved in Hermes’ .env. Stored values are never displayed here.',
        aside: jsx('span', { 'aria-live': 'polite', children: secretsNote
          ? jsx(Badge, { variant: secretsNote.kind === 'error' ? 'warn' : 'muted', size: 'xs', children: secretsNote.text })
          : null })
      }),
      secrets.length
        ? jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 16 }, children: SECRET_GROUPS.map(group => {
            const groupFields = group.keys.map(key => secretByKey.get(key)).filter(Boolean)
            if (!groupFields.length) return null
            return jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 6 }, children: [
              jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 2 }, children: [
                jsx('span', { style: { fontSize: '0.82rem', fontWeight: 600, color: PRIMARY }, children: group.title }),
                group.note
                  ? jsx('span', { style: { fontSize: '0.75rem', lineHeight: 1.4, color: SECONDARY }, children: group.note })
                  : null
              ] }),
              jsxs('div', {
                style: { display: 'flex', flexDirection: 'column', borderRadius: 6, border: DIVIDER, overflow: 'hidden' },
                children: groupFields.map((field, index) => {
                  const hasValue = Boolean(field.has_value)
                  const editing = editingSecret === field.key
                  const clearing = clearingSecret === field.key
                  const sharedNote = SECRET_SHARED_NOTES[field.key] || null
                  const helpVisible = Boolean(helpOpen[field.key])
                  return jsxs('div', {
                    style: {
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 6,
                      padding: '10px 12px',
                      borderTop: index === 0 ? 'none' : DIVIDER,
                      background: editing || clearing ? TINT : 'transparent'
                    },
                    children: [
                      jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }, children: [
                        jsx('span', { style: { fontSize: '0.8rem', fontWeight: 500, color: PRIMARY }, children: field.label }),
                        jsx(Badge, { variant: hasValue ? 'ok' : 'muted', size: 'xs', children: hasValue ? 'Set' : 'Not set' }),
                        jsx('span', { style: { flex: '1 1 auto' } }),
                        !editing && !clearing ? jsx(Button, {
                          variant: 'ghost',
                          size: 'xs',
                          disabled: secretsSaving,
                          onClick: () => startSecretEdit(field.key),
                          children: hasValue ? 'Replace' : 'Add'
                        }, 'edit') : null,
                        hasValue && !editing && !clearing ? jsx(Button, {
                          variant: 'ghost',
                          size: 'xs',
                          disabled: secretsSaving,
                          onClick: () => startSecretClear(field.key),
                          children: 'Clear'
                        }, 'clear') : null
                      ] }),
                      sharedNote
                        ? jsx('span', { style: { fontSize: '0.72rem', lineHeight: 1.4, color: SECONDARY }, children: sharedNote })
                        : null,
                      field.description
                        ? jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 4 }, children: [
                            jsx('button', {
                              type: 'button',
                              'aria-expanded': helpVisible,
                              onClick: () => setHelpOpen(prev => ({ ...prev, [field.key]: !prev[field.key] })),
                              style: {
                                alignSelf: 'flex-start',
                                padding: 0,
                                border: 'none',
                                background: 'none',
                                cursor: 'pointer',
                                color: ACCENT,
                                fontSize: '0.72rem'
                              },
                              children: helpVisible ? 'Hide help' : 'Where to find it'
                            }),
                            helpVisible
                              ? jsx('div', {
                                  style: { fontSize: '0.75rem', lineHeight: 1.45, color: SECONDARY },
                                  children: field.description
                                })
                              : null
                          ] })
                        : null,
                      editing
                        ? jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', marginTop: 2 }, children: [
                            jsx('input', {
                              type: 'password',
                              autoComplete: 'off',
                              spellCheck: false,
                              autoFocus: true,
                              disabled: secretsSaving,
                              placeholder: 'Paste…',
                              'aria-label': field.label,
                              value: secretDraft,
                              onChange: event => setSecretDraft(event.target.value),
                              onKeyDown: event => {
                                if (event.key === 'Enter') {
                                  event.preventDefault()
                                  void saveSecret()
                                } else if (event.key === 'Escape') {
                                  event.preventDefault()
                                  cancelSecretEdit()
                                }
                              },
                              style: { ...INPUT_STYLE, flex: '1 1 220px', maxWidth: 420 }
                            }),
                            jsx(Button, {
                              variant: 'secondary',
                              size: 'xs',
                              disabled: secretsSaving || !String(secretDraft || '').trim(),
                              onClick: () => void saveSecret(),
                              children: secretsSaving ? 'Saving…' : 'Save'
                            }, 'save'),
                            jsx(Button, {
                              variant: 'ghost',
                              size: 'xs',
                              disabled: secretsSaving,
                              onClick: cancelSecretEdit,
                              children: 'Cancel'
                            }, 'cancel')
                          ] })
                        : null,
                      clearing
                        ? jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', marginTop: 2 }, children: [
                            jsx('span', { style: { fontSize: '0.76rem', color: SECONDARY }, children: 'Remove this credential from Hermes?' }),
                            jsx(Button, {
                              variant: 'secondary',
                              size: 'xs',
                              disabled: secretsSaving,
                              onClick: () => void confirmSecretClear(),
                              children: secretsSaving ? 'Removing…' : 'Remove'
                            }, 'remove'),
                            jsx(Button, {
                              variant: 'ghost',
                              size: 'xs',
                              disabled: secretsSaving,
                              onClick: () => setClearingSecret(null),
                              children: 'Cancel'
                            }, 'cancel')
                          ] })
                        : null
                    ]
                  }, field.key)
                })
              })
            ] }, group.title)
          }) })
        : configUnavailable
          ? jsx('div', {
              style: { fontSize: '0.75rem', lineHeight: 1.4, color: SECONDARY },
              children: 'Credentials are unavailable right now. Restart the gateway so the plugin backend reloads, then reopen this page.'
            })
          : config.isLoading
            ? jsxs('div', {
                style: { display: 'flex', alignItems: 'center', gap: 8, color: MUTED, fontSize: '0.76rem' },
                children: [jsx(GlyphSpinner, { ariaLabel: 'Loading credentials' }), 'Loading credentials…']
              })
            : jsx('div', {
                style: { fontSize: '0.76rem', color: MUTED },
                children: 'No credential fields are available.'
              })
    ] })
  ] })
}

export default {
  id: ID,
  name: 'Hermes Quota Sidebar',
  register(ctx) {
    ctx.setInterval(() => nowAtom.set(Date.now()), TICK_MS)
    ctx.onEvent('plugin.quota-sidebar.settings.changed', () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY })
      queryClient.invalidateQueries({ queryKey: [ID, 'settings'] })
    })
    if (usesWorkspacePane()) {
      // A plugin pane's own close disables a single-pane plugin in Desktop. The
      // workspace door closes cleanly and leaves the chip/settings alive; the
      // chip re-opens it on demand.
      if (typeof ctx.onDispose === 'function') {
        ctx.onDispose(() => {
          const close = quotaWorkspaceCloser
          if (!close) return
          quotaClosingForDispose = true
          try {
            close()
          } finally {
            quotaClosingForDispose = false
            quotaWorkspaceCloser = null
          }
        })
      }
      let closedByUser = false
      try {
        closedByUser = ctx.storage.get(PANE_CLOSED_KEY, false) === true
      } catch (err) {
        /* storage is best-effort */
      }
      if (!closedByUser) {
        const openPane = () => showQuotaPane(ctx)
        if (typeof ctx.setTimeout === 'function') ctx.setTimeout(openPane, 0)
        else openPane()
      }
    } else {
      ctx.register({
        id: 'usage-pane',
        area: 'panes',
        title: 'Quota',
        data: { placement: 'right', width: '320px', minWidth: '260px' },
        render: () => jsx(UsagePane, { ctx })
      })
    }
    ctx.register({
      id: 'quota-chip',
      area: STATUSBAR_AREAS.right,
      order: 84,
      render: () => jsx(QuotaChip, { ctx })
    })
    if (typeof ctx.registerSettingsPage === 'function') {
      ctx.registerSettingsPage({
        id: 'settings',
        title: 'Hermes Quota Sidebar',
        order: 60,
        render: () => jsx(PluginSettings, { ctx })
      })
    }
  }
}