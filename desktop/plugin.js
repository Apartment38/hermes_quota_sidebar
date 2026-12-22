/**
 * Hermes Quota Sidebar — remaining AI quota, credits, reset times and banked manual
 * resets for the providers configured in Hermes, as a right-hand sidebar pane.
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
  ScrollArea,
  Tip,
  atom,
  haptic,
  icons,
  relativeTime,
  useMutation,
  useQuery,
  useQueryClient,
  useValue
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'quota-sidebar'
const VERSION = '0.1.0'
const QUERY_KEY = [ID, 'usage']
const TICK_MS = 30000
const POLL_MS = 60000
const REFRESH_POLL_MS = 2000

/** Shared clock so every countdown re-renders together, without a bare timer. */
const nowAtom = atom(Date.now())

const MUTED = 'var(--ui-text-tertiary)'
const SECONDARY = 'var(--ui-text-secondary)'
const PRIMARY = 'var(--ui-text-primary)'
const ACCENT = 'var(--ui-accent)'
const TRACK = 'color-mix(in srgb, var(--ui-text-quaternary) 22%, transparent)'
const TINT = 'color-mix(in srgb, var(--ui-accent) 10%, transparent)'
const DIVIDER = '1px solid var(--ui-stroke-secondary)'

function pctText(value) {
  return typeof value === 'number' && isFinite(value) ? `${Math.round(value)}%` : ''
}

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

function Bar({ used }) {
  const clamped = Math.max(0, Math.min(100, typeof used === 'number' && isFinite(used) ? used : 0))
  return jsx('div', {
    role: 'progressbar',
    'aria-valuemin': 0,
    'aria-valuemax': 100,
    'aria-valuenow': Math.round(clamped),
    style: { height: 4, borderRadius: 999, overflow: 'hidden', background: TRACK },
    children: jsx('div', {
      style: {
        width: `${clamped}%`,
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
      used !== null ? jsx(Bar, { used }) : null,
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

function ProviderCard({ provider, now, onOpen }) {
  const status = provider.status

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: 8, padding: '10px 12px', borderBottom: DIVIDER },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 },
        children: [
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
          provider.stale
            ? jsx('span', { style: { marginLeft: 'auto', fontSize: '0.64rem', color: MUTED }, children: 'stale' })
            : null,
          status === 'needs_setup'
            ? jsx('span', { style: { marginLeft: 'auto', fontSize: '0.64rem', color: MUTED }, children: 'needs setup' })
            : null,
          status === 'error' && !provider.stale
            ? jsx('span', { style: { marginLeft: 'auto', fontSize: '0.64rem', color: MUTED }, children: 'error' })
            : null
        ]
      }),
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
      (provider.links || []).length
        ? jsx(LinkRow, { link: provider.links[0], onOpen })
        : null
    ]
  })
}

function UsagePane({ ctx }) {
  const queryClient = useQueryClient()
  const now = useValue(nowAtom)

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
      if (data) queryClient.setQueryData(QUERY_KEY, data)
      queryClient.invalidateQueries({ queryKey: QUERY_KEY })
    }
  })

  const open = url => {
    if (typeof url !== 'string' || !url.startsWith('https://')) return
    void ctx.os.openExternal(url)
  }

  const data = usage.data
  const providers = (data && Array.isArray(data.providers) && data.providers) || []
  const refreshing = Boolean((data && data.refreshing) || usage.isFetching || refresh.isPending)
  const updatedAt = data && data.refreshed_at ? Date.parse(data.refreshed_at) : NaN
  const updated = isFinite(updatedAt) ? relativeTime(updatedAt, now) : null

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
        jsx('span', { style: { fontSize: '0.8rem', fontWeight: 600, color: PRIMARY }, children: 'Usage is unavailable' }),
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
    body = providers.map(provider =>
      jsx(ProviderCard, { provider, now, onOpen: open }, provider.id || provider.name)
    )
  }

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 },
    children: [
      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          gap: 8,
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
          jsx(Tip, {
            label: 'Refresh now',
            children: jsx(Button, {
              variant: 'ghost',
              size: 'icon',
              'aria-label': 'Refresh quota',
              disabled: Boolean(refresh.isPending),
              onClick: () => refresh.mutate(),
              children: refreshing
                ? jsx(GlyphSpinner, { ariaLabel: 'Refreshing' })
                : jsx(icons.RefreshCw, { size: 14, 'aria-hidden': true })
            })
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

export default {
  id: ID,
  name: 'Hermes Quota Sidebar',
  register(ctx) {
    ctx.setInterval(() => nowAtom.set(Date.now()), TICK_MS)
    ctx.register({
      id: 'usage-pane',
      area: 'panes',
      title: 'Quota',
      data: { placement: 'right', width: '320px', minWidth: '260px' },
      render: () => jsx(UsagePane, { ctx })
    })
  }
}