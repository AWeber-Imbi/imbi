import { useState } from 'react'

import { useNavigate } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { getMyIdentities } from '@/api/endpoints'
import { pluginWidgetText } from '@/components/plugin-packages'
import { Button } from '@/components/ui/button'
import { useConnectableIdentities } from '@/hooks/useConnectableIdentities'
import { settingsPath } from '@/lib/nav'
import { storage } from '@/lib/storage'
import type { IdentityConnectionResponse } from '@/types'

// Integration id → the time (ms) until which "Not now" hides its row.
const SNOOZE_KEY = 'imbi-home-connection-snooze'
const SNOOZE_MS = 86_400_000

/**
 * One amber row for each identity integration that is not connected,
 * or whose connection expired or was revoked. "Not now" hides a row
 * for one day.
 */
export function ConnectionsBanner({ orgSlug }: { orgSlug: string }) {
  const navigate = useNavigate()
  const [snoozes, setSnoozes] = useState(loadSnoozes)
  const { connectable } = useConnectableIdentities(orgSlug)
  const { data: identities } = useQuery({
    queryFn: ({ signal }) => getMyIdentities(signal),
    queryKey: ['me-identities'],
    staleTime: 5 * 60 * 1000,
  })
  if (!identities) return null
  const byId = new Map(identities.map((c) => [c.integration_id, c]))
  const now = Date.now()
  const rows = connectable.flatMap(({ integration, plugin }) => {
    const id = integration.id
    const conn = id ? byId.get(id) : undefined
    if (!id || conn?.status === 'active' || (snoozes[id] ?? 0) > now) return []
    return [{ conn, id, label: integration.name, plugin }]
  })
  if (rows.length === 0) return null

  const snooze = (id: string) => {
    const next = { ...snoozes, [id]: Date.now() + SNOOZE_MS }
    storage.setItem(SNOOZE_KEY, JSON.stringify(next))
    setSnoozes(next)
  }

  return (
    <div
      aria-label="Connections that need you"
      className="flex flex-col gap-1.5"
      role="region"
    >
      {rows.map(({ conn, id, label, plugin }) => (
        <div
          className="bg-amber-bg text-amber-text flex flex-wrap items-center gap-x-3.5 gap-y-2 rounded-lg px-3.5 py-2 text-sm"
          key={id}
        >
          <span className="min-w-0 flex-[1_1_420px]">
            <strong className="font-medium">{headline(label, conn)}</strong>{' '}
            {pluginWidgetText(plugin) ||
              plugin.description ||
              `Imbi can act on your behalf in ${label} once you link your account.`}
          </span>
          <Button
            className="h-7.5 rounded-lg px-3 text-[13px]"
            onClick={() =>
              navigate(
                `${settingsPath('connections')}?connect=${encodeURIComponent(id)}`,
              )
            }
            type="button"
          >
            {conn ? 'Reconnect' : 'Connect'} {label}
          </Button>
          <Button
            aria-label={`Remind me later about ${label}`}
            className="text-amber-text h-7.5 px-2 text-[13px] underline underline-offset-[3px]"
            onClick={() => snooze(id)}
            type="button"
            variant="link"
          >
            Not now
          </Button>
        </div>
      ))}
    </div>
  )
}

function headline(label: string, c?: IdentityConnectionResponse): string {
  if (c?.status === 'expired') {
    const at = c.expires_at
      ? ` on ${new Date(c.expires_at).toLocaleString('en-US', {
          day: 'numeric',
          hour: 'numeric',
          minute: '2-digit',
          month: 'short',
        })}`
      : ''
    return `Your ${label} connection expired${at}.`
  }
  if (c?.status === 'revoked') return `Your ${label} connection was revoked.`
  return `${label} is not connected.`
}

function loadSnoozes(): Record<string, number> {
  try {
    const parsed: unknown = JSON.parse(storage.getItem(SNOOZE_KEY) ?? '{}')
    return parsed && typeof parsed === 'object'
      ? (parsed as Record<string, number>)
      : {}
  } catch {
    return {}
  }
}
