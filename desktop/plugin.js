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
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'quota-sidebar'
const VERSION = '0.7.0'
const QUERY_KEY = [ID, 'usage']
const TICK_MS = 30000
const POLL_MS = 60000
const REFRESH_POLL_MS = 2000
const COLLAPSED_KEY = 'collapsed'
const OPENDESIGN_ID = 'open-design'
const PANE_ID = `${ID}:usage-pane`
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

/** Status-bar chip: the current chat provider's remaining quota, opening the Quota pane on click. */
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

  const providers = (usage.data && Array.isArray(usage.data.providers) && usage.data.providers) || []
  const slug = current.data && current.data.provider
  const quotaId = quotaIdFor(slug, providers)
  const provider = quotaId ? providers.find(item => item.id === quotaId) : null
  if (!provider) return null

  const figure = providerFigure(provider)
  const short = CHIP_SHORT_NAMES[provider.id] || provider.name
  const label = [short, figure].filter(Boolean).join(' ')
  const open = () => {
    haptic('tap')
    if (typeof host.revealPane === 'function') host.revealPane(PANE_ID)
    else if (typeof ctx.runAction === 'function') void ctx.runAction('view.toggleRightSidebar')
  }

  return jsx(Tip, {
    label: providerTooltip(provider),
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

/** Settings ▸ Plugins ▸ Hermes Quota Sidebar: provider order, preferences, credentials. */
function NumberField({ label, hint, value, min, max, onChange, disabled }) {
  return jsxs('label', {
    style: { display: 'flex', flexDirection: 'column', gap: 2, minWidth: 0 },
    children: [
      jsx('span', { style: { fontSize: '0.78rem', color: PRIMARY }, children: label }),
      hint ? jsx('span', { style: { fontSize: '0.66rem', color: MUTED }, children: hint }) : null,
      jsx('input', {
        type: 'number',
        min,
        max,
        step: 1,
        disabled: Boolean(disabled),
        value: value === null || value === undefined ? '' : String(value),
        onChange: event => onChange(event.target.value),
        style: {
          height: 28,
          width: 110,
          marginTop: 2,
          borderRadius: 4,
          border: '1px solid var(--ui-stroke-tertiary)',
          background: 'transparent',
          color: PRIMARY,
          padding: '0 6px',
          fontSize: '0.8rem',
          fontVariantNumeric: 'tabular-nums'
        }
      })
    ]
  })
}

function SectionTitle({ title, note }) {
  return jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 2 }, children: [
    jsx('span', { style: { fontSize: '0.9rem', fontWeight: 600, color: PRIMARY }, children: title }),
    note ? jsx('span', { style: { fontSize: '0.72rem', color: SECONDARY }, children: note }) : null
  ] })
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
  const [selected, setSelected] = useState(null)
  const [dragId, setDragId] = useState(null)
  const [dropTarget, setDropTarget] = useState(null)
  const [orderSaving, setOrderSaving] = useState(false)
  const [orderNote, setOrderNote] = useState(null)

  const [prefsState, setPrefs] = useState(null)
  const [prefsSaving, setPrefsSaving] = useState(false)
  const [prefsNote, setPrefsNote] = useState(null)

  const [secretInputs, setSecretInputs] = useState({})
  const [secretsSaving, setSecretsSaving] = useState(false)
  const [secretsNote, setSecretsNote] = useState(null)

  const configData = config.data
  const configUnavailable = Boolean(config.isError) && !configData
  const storedSettings = (configData && configData.settings) || null
  // Until the user edits a field, the form mirrors the saved settings.
  const prefs =
    prefsState ||
    (storedSettings
      ? {
          refresh_seconds: Number(storedSettings.refresh_seconds) || 300,
          venice_rollover_day: Number(storedSettings.venice_rollover_day) || 0,
          opendesign_rollover_day: Number(storedSettings.opendesign_rollover_day) || 0,
          hidden_providers: Array.isArray(storedSettings.hidden_providers) ? storedSettings.hidden_providers.slice() : []
        }
      : null)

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
  const hiddenSet = new Set((prefs && prefs.hidden_providers) || [])

  const commitOrder = async nextIds => {
    setOrder(nextIds)
    setOrderSaving(true)
    setOrderNote(null)
    try {
      const result = await ctx.rest('/order', { method: 'POST', body: { order: nextIds } })
      if (!result || result.ok === false) throw new Error('order write refused')
      if (Array.isArray(result.order)) setOrder(result.order)
      haptic('tap')
      setOrderNote('Saved — the Quota pane and the status bar chip follow this order.')
      client.invalidateQueries({ queryKey: QUERY_KEY })
      client.invalidateQueries({ queryKey: [ID, 'order-editor'] })
    } catch (err) {
      setOrderNote('Could not save the provider order. Try again.')
    } finally {
      setOrderSaving(false)
    }
  }

  const move = (id, delta) => {
    const ids = rows.map(provider => provider.id)
    const from = ids.indexOf(id)
    const to = from + delta
    if (from < 0 || to < 0 || to >= ids.length) return
    ;[ids[from], ids[to]] = [ids[to], ids[from]]
    setSelected(id)
    void commitOrder(ids)
  }

  const dropOn = targetId => {
    const dragged = dragId
    setDragId(null)
    setDropTarget(null)
    if (!dragged || dragged === targetId) return
    const ids = rows.map(provider => provider.id).filter(id => id !== dragged)
    const at = ids.indexOf(targetId)
    if (at < 0) return
    ids.splice(at, 0, dragged)
    setSelected(dragged)
    void commitOrder(ids)
  }

  const selectedIndex = selected ? rows.findIndex(provider => provider.id === selected) : -1

  const savePrefs = async () => {
    if (!prefs) return
    const values = {
      refresh_seconds: Math.max(60, Math.min(3600, Math.round(Number(prefs.refresh_seconds) || 300))),
      venice_rollover_day: Math.max(0, Math.min(31, Math.round(Number(prefs.venice_rollover_day) || 0))),
      opendesign_rollover_day: Math.max(0, Math.min(31, Math.round(Number(prefs.opendesign_rollover_day) || 0))),
      hidden_providers: prefs.hidden_providers
    }
    setPrefsSaving(true)
    setPrefsNote(null)
    try {
      const result = await ctx.rest('/settings', { method: 'POST', body: { values } })
      if (!result || result.ok === false) throw new Error('settings write refused')
      if (result.settings) {
        const saved = result.settings
        setPrefs({
          refresh_seconds: Number(saved.refresh_seconds) || 300,
          venice_rollover_day: Number(saved.venice_rollover_day) || 0,
          opendesign_rollover_day: Number(saved.opendesign_rollover_day) || 0,
          hidden_providers: Array.isArray(saved.hidden_providers) ? saved.hidden_providers.slice() : []
        })
      } else {
        setPrefs(values)
      }
      haptic('tap')
      setPrefsNote('Saved')
      client.invalidateQueries({ queryKey: [ID, 'settings'] })
      client.invalidateQueries({ queryKey: QUERY_KEY })
      client.invalidateQueries({ queryKey: [ID, 'order-editor'] })
    } catch (err) {
      setPrefsNote('Could not save these settings.')
    } finally {
      setPrefsSaving(false)
    }
  }

  const toggleHidden = id => {
    if (!prefs) return
    const next = prefs.hidden_providers.includes(id)
      ? prefs.hidden_providers.filter(item => item !== id)
      : [...prefs.hidden_providers, id]
    setPrefs({ ...prefs, hidden_providers: next })
  }

  const saveSecrets = async () => {
    const set = {}
    for (const [key, value] of Object.entries(secretInputs)) {
      if (typeof value === 'string' && value.trim()) set[key] = value.trim()
    }
    if (!Object.keys(set).length) {
      setSecretsNote('Paste a value first.')
      return
    }
    setSecretsSaving(true)
    setSecretsNote(null)
    try {
      const result = await ctx.rest('/settings/secrets', { method: 'POST', body: { set } })
      if (!result || !result.ok) throw new Error('secret write refused')
      setSecretInputs({})
      haptic('tap')
      setSecretsNote('Saved — the panel refreshes with the new credentials.')
      client.invalidateQueries({ queryKey: [ID, 'settings'] })
      client.invalidateQueries({ queryKey: QUERY_KEY })
    } catch (err) {
      setSecretsNote('Could not save the credentials.')
    } finally {
      setSecretsSaving(false)
    }
  }

  const clearSecret = async key => {
    setSecretsSaving(true)
    setSecretsNote(null)
    try {
      const result = await ctx.rest('/settings/secrets', { method: 'POST', body: { clear: [key] } })
      if (!result || !result.ok) throw new Error('secret clear refused')
      setSecretsNote('Cleared.')
      client.invalidateQueries({ queryKey: [ID, 'settings'] })
      client.invalidateQueries({ queryKey: QUERY_KEY })
    } catch (err) {
      setSecretsNote('Could not clear the credential.')
    } finally {
      setSecretsSaving(false)
    }
  }

  if (usage.isLoading && !data) {
    return jsxs('div', {
      style: { display: 'flex', alignItems: 'center', gap: 8, color: MUTED, fontSize: '0.8rem' },
      children: [jsx(GlyphSpinner, { ariaLabel: 'Reading providers' }), 'Reading providers…']
    })
  }
  if (usage.isError && !data) {
    return jsx('div', {
      style: { fontSize: '0.8rem', color: SECONDARY },
      children: 'Could not read the detected providers. Check that the plugin is enabled and the gateway restarted.'
    })
  }

  const secrets = (configData && Array.isArray(configData.secrets) && configData.secrets) || []
  const orderNoteText =
    orderNote ||
    'Drag a row, or select one and use the buttons. The order also applies to the Quota pane and the status bar chip.'

  return jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 18, maxWidth: 600 }, children: [
    // ---- Provider order ---------------------------------------------------
    jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 8 }, children: [
      jsx(SectionTitle, { title: 'Provider order', note: orderNoteText }),
      rows.length
        ? jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 6 }, children: [
            jsxs('div', { style: { display: 'flex', gap: 6, alignItems: 'center' }, children: [
              jsx(Button, {
                variant: 'secondary',
                size: 'xs',
                disabled: selectedIndex <= 0 || orderSaving,
                onClick: () => move(selected, -1),
                children: jsxs('span', { style: { display: 'inline-flex', alignItems: 'center', gap: 3 }, children: [
                  jsx(icons.ChevronUp, { size: 12, 'aria-hidden': true }),
                  'Move up'
                ] })
              }),
              jsx(Button, {
                variant: 'secondary',
                size: 'xs',
                disabled: selectedIndex < 0 || selectedIndex >= rows.length - 1 || orderSaving,
                onClick: () => move(selected, 1),
                children: jsxs('span', { style: { display: 'inline-flex', alignItems: 'center', gap: 3 }, children: [
                  jsx(icons.ChevronDown, { size: 12, 'aria-hidden': true }),
                  'Move down'
                ] })
              }),
              jsx('span', { style: { fontSize: '0.7rem', color: MUTED }, children: selected ? '' : 'Select a provider first' })
            ] }),
            jsx('div', {
              style: { display: 'flex', flexDirection: 'column', borderRadius: 6, border: DIVIDER, overflow: 'hidden' },
              children: rows.map((provider, index) => {
                const isSelected = provider.id === selected
                const isDrop = provider.id === dropTarget
                return jsxs('div', {
                  draggable: true,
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
                  onClick: () => setSelected(provider.id),
                  role: 'button',
                  tabIndex: 0,
                  'aria-pressed': isSelected,
                  'aria-label': `${provider.name}, position ${index + 1} of ${rows.length}. ${isSelected ? 'Selected.' : 'Select to move.'}`,
                  style: {
                    display: 'flex',
                    alignItems: 'center',
                    gap: 8,
                    padding: '7px 10px',
                    cursor: 'grab',
                    background: isDrop || isSelected ? TINT : 'transparent',
                    borderTop: index === 0 ? 'none' : DIVIDER,
                    outline: isDrop ? `1px dashed ${ACCENT}` : 'none',
                    outlineOffset: -1,
                    opacity: dragId === provider.id ? 0.5 : 1,
                    userSelect: 'none'
                  },
                  children: [
                    jsx(icons.MoreVertical, { size: 13, 'aria-hidden': true, style: { color: MUTED } }),
                    jsx('span', {
                      style: {
                        flex: '1 1 auto',
                        minWidth: 0,
                        fontSize: '0.8rem',
                        color: PRIMARY,
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap'
                      },
                      children: provider.name
                    }),
                    provider.plan ? jsx(Badge, { variant: 'muted', size: 'xs', children: provider.plan }) : null,
                    hiddenSet.has(provider.id) ? jsx(Badge, { variant: 'muted', size: 'xs', children: 'hidden' }) : null,
                    jsx('span', {
                      style: { fontSize: '0.68rem', color: MUTED, fontVariantNumeric: 'tabular-nums' },
                      children: `#${index + 1}`
                    })
                  ]
                }, provider.id)
              })
            })
          ] })
        : jsx('div', {
            style: { fontSize: '0.8rem', color: MUTED },
            children: 'No providers detected yet. Configure a provider in Hermes, then come back.'
          })
    ] }),

    // ---- Preferences ------------------------------------------------------
    jsxs('div', {
      style: { display: 'flex', flexDirection: 'column', gap: 10, paddingTop: 14, borderTop: DIVIDER },
      children: [
        jsx(SectionTitle, { title: 'Preferences', note: prefsNote || 'Applied to the background refresh and the rollover rows.' }),
        prefs
          ? jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 12 }, children: [
              jsxs('div', { style: { display: 'flex', gap: 16, flexWrap: 'wrap' }, children: [
                jsx(NumberField, {
                  label: 'Refresh interval (s)',
                  hint: '60–3600',
                  value: prefs.refresh_seconds,
                  min: 60,
                  max: 3600,
                  disabled: prefsSaving,
                  onChange: value => setPrefs({ ...prefs, refresh_seconds: value })
                }),
                jsx(NumberField, {
                  label: 'Venice rollover day',
                  hint: '1–31 (UTC), 0 = off',
                  value: prefs.venice_rollover_day,
                  min: 0,
                  max: 31,
                  disabled: prefsSaving,
                  onChange: value => setPrefs({ ...prefs, venice_rollover_day: value })
                }),
                jsx(NumberField, {
                  label: 'OpenDesign rollover day',
                  hint: '1–31 (UTC), 0 = off',
                  value: prefs.opendesign_rollover_day,
                  min: 0,
                  max: 31,
                  disabled: prefsSaving,
                  onChange: value => setPrefs({ ...prefs, opendesign_rollover_day: value })
                })
              ] }),
              jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 4 }, children: [
                jsx('span', { style: { fontSize: '0.78rem', color: PRIMARY }, children: 'Hidden providers' }),
                jsx('span', { style: { fontSize: '0.66rem', color: MUTED }, children: 'Ticked providers stay out of the Quota pane and the status bar chip.' }),
                rows.length
                  ? jsxs('div', { style: { display: 'flex', flexWrap: 'wrap', gap: 10, marginTop: 2 }, children: rows.map(provider =>
                      jsxs('label', {
                        style: { display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: '0.76rem', color: SECONDARY, cursor: 'pointer' },
                        children: [
                          jsx('input', {
                            type: 'checkbox',
                            checked: hiddenSet.has(provider.id),
                            disabled: prefsSaving,
                            onChange: () => toggleHidden(provider.id)
                          }),
                          jsx('span', { children: provider.name })
                        ]
                      }, `hide-${provider.id}`)
                    ) })
                  : null
              ] }),
              jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 8 }, children: [
                jsx(Button, {
                  variant: 'secondary',
                  size: 'xs',
                  disabled: prefsSaving,
                  onClick: () => void savePrefs(),
                  children: prefsSaving ? 'Saving…' : 'Save preferences'
                }),
                prefsNote ? jsx('span', { style: { fontSize: '0.68rem', color: MUTED }, children: prefsNote }) : null
              ] })
            ] })
          : configUnavailable
            ? jsx('div', {
                style: { fontSize: '0.76rem', color: SECONDARY },
                children: 'Settings are unavailable right now. Restart the gateway so the plugin backend reloads, then reopen this page.'
              })
            : jsxs('div', {
                style: { display: 'flex', alignItems: 'center', gap: 8, color: MUTED, fontSize: '0.76rem' },
                children: [jsx(GlyphSpinner, { ariaLabel: 'Loading settings' }), 'Loading settings…']
              })
      ]
    }),

    // ---- Credentials ------------------------------------------------------
    jsxs('div', {
      style: { display: 'flex', flexDirection: 'column', gap: 10, paddingTop: 14, borderTop: DIVIDER },
      children: [
        jsx(SectionTitle, {
          title: 'Credentials',
          note: secretsNote || 'Stored in Hermes’ .env through its secret scope; values are never shown again.'
        }),
        secrets.length
          ? jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 }, children: [
              ...secrets.map(field => {
                const hasValue = Boolean(field.has_value)
                return jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: 3 }, children: [
                  jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }, children: [
                    jsx('span', { style: { fontSize: '0.78rem', color: PRIMARY }, children: field.label }),
                    jsx(Badge, { variant: hasValue ? 'ok' : 'muted', size: 'xs', children: hasValue ? 'set' : 'not set' }),
                    hasValue
                      ? jsx(Button, {
                          variant: 'ghost',
                          size: 'xs',
                          disabled: secretsSaving,
                          onClick: () => void clearSecret(field.key),
                          children: 'Clear'
                        })
                      : null
                  ] }),
                  field.description
                    ? jsx('span', { style: { fontSize: '0.66rem', color: MUTED }, children: field.description })
                    : null,
                  jsx('input', {
                    type: 'password',
                    autoComplete: 'off',
                    spellCheck: false,
                    disabled: secretsSaving,
                    placeholder: hasValue ? 'Replace…' : 'Paste…',
                    value: secretInputs[field.key] || '',
                    onChange: event => setSecretInputs({ ...secretInputs, [field.key]: event.target.value }),
                    style: {
                      height: 28,
                      width: '100%',
                      maxWidth: 420,
                      borderRadius: 4,
                      border: '1px solid var(--ui-stroke-tertiary)',
                      background: 'transparent',
                      color: PRIMARY,
                      padding: '0 6px',
                      fontSize: '0.76rem'
                    }
                  })
                ] }, field.key)
              }),
              jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 8 }, children: [
                jsx(Button, {
                  variant: 'secondary',
                  size: 'xs',
                  disabled: secretsSaving,
                  onClick: () => void saveSecrets(),
                  children: secretsSaving ? 'Saving…' : 'Save credentials'
                }),
                secretsNote ? jsx('span', { style: { fontSize: '0.68rem', color: MUTED }, children: secretsNote }) : null
              ] })
            ] })
          : configUnavailable
            ? jsx('div', {
                style: { fontSize: '0.76rem', color: SECONDARY },
                children: 'Credentials are unavailable right now. Restart the gateway so the plugin backend reloads, then reopen this page.'
              })
            : jsxs('div', {
                style: { display: 'flex', alignItems: 'center', gap: 8, color: MUTED, fontSize: '0.76rem' },
                children: [jsx(GlyphSpinner, { ariaLabel: 'Loading credentials' }), 'Loading credentials…']
              })
      ]
    })
  ] })
}

export default {
  id: ID,
  name: 'Hermes Quota Sidebar',
  register(ctx) {
    ctx.setInterval(() => nowAtom.set(Date.now()), TICK_MS)
    ctx.onEvent('plugin.quota-sidebar.settings.changed', () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY })
    })
    ctx.register({
      id: 'usage-pane',
      area: 'panes',
      title: 'Quota',
      data: { placement: 'right', width: '320px', minWidth: '260px' },
      render: () => jsx(UsagePane, { ctx })
    })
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