import { type ReactNode, useEffect, useState } from 'react'

import { Link } from 'react-router-dom'

import {
  AlertTriangle,
  Bug,
  ExternalLink,
  Plug,
  RefreshCw,
  Unplug,
} from 'lucide-react'

import type { ErrorRange, ErrorRow } from '@/api/errors'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { useUrlParam } from '@/hooks/useUrlParam'
import { apiErrorCode, extractApiErrorDetail } from '@/lib/apiError'
import { settingsPath } from '@/lib/nav'
import { cn } from '@/lib/utils'

const RANGES: ErrorRange[] = ['24h', '7d', '14d', '30d']

export const RANGE_LABEL: Record<ErrorRange, string> = {
  '7d': '7 days',
  '14d': '14 days',
  '24h': '24 hours',
  '30d': '30 days',
}

export const STATUSES = [
  ['unresolved', 'Unresolved'],
  ['resolved', 'Resolved'],
  ['muted', 'Muted'],
  ['all', 'All statuses'],
] as const

const PROVIDERS: Record<string, string> = {
  posthog: 'PostHog',
  sentry: 'Sentry',
}

export const providerName = (slug?: null | string) =>
  (slug && (PROVIDERS[slug] ?? slug)) || 'The provider'

/**
 * Sentry sorts high to low only, so an ascending sort of a list that is
 * cut short covers only what Imbi read.
 */
export const ascendingNote = (
  provider: null | string | undefined,
  direction: string | undefined,
  truncated: boolean | undefined,
  scope = '',
) =>
  truncated && direction === 'asc' && provider === 'sentry'
    ? ` Sentry cannot sort ascending: this order covers only the first 100 errors${scope}.`
    : ''

/** The environment that a list shows when the URL names none. */
export const defaultEnvironment = (slugs: string[]) =>
  slugs.find((s) => s === 'production' || s === 'prod') ?? 'all'

export const titleCase = (value: string) =>
  value.charAt(0).toUpperCase() + value.slice(1).replace(/_/g, ' ')

/** The state of a row: the substatus of the provider, else the status. */
export const stateOf = (row: ErrorRow) => titleCase(row.substatus || row.status)

export const severityOf = (row: ErrorRow) =>
  row.severity ? titleCase(row.severity) : 'Not set'

const SEVERITY_RANK = { critical: 4, high: 3, low: 1, medium: 2 }

export const severityRank = (row: ErrorRow) =>
  row.severity ? SEVERITY_RANK[row.severity] : null

export const SEVERITY_CLASS: Record<string, string> = {
  critical: 'text-danger font-medium',
  high: 'text-danger font-medium',
  low: 'text-secondary',
  medium: 'text-warning',
}

const STATE_VARIANT: Record<string, 'danger' | 'info' | 'warning'> = {
  escalating: 'warning',
  new: 'info',
  regressed: 'danger',
}

export function RangeControl({
  onChange,
  value,
}: {
  onChange: (range: ErrorRange) => void
  value: ErrorRange
}) {
  return (
    <SegmentedControl
      aria-label="Time range"
      onValueChange={(v) => onChange(v as ErrorRange)}
      value={value}
    >
      {RANGES.map((r) => (
        <SegmentedControlItem key={r} value={r}>
          {r}
        </SegmentedControlItem>
      ))}
    </SegmentedControl>
  )
}

export function StateBadge({ row }: { row: ErrorRow }) {
  return (
    <Badge variant={STATE_VARIANT[row.substatus ?? ''] ?? 'neutral'}>
      {stateOf(row)}
    </Badge>
  )
}

/** Event counts as small bars. The numbers are in the Events column. */
export function Trend({ values }: { values: number[] }) {
  const max = Math.max(1, ...values)
  return (
    <div aria-hidden className="flex h-6 w-28 items-end gap-px">
      {values.map((v, i) => (
        <span
          className="bg-action flex-1 rounded-[1px]"
          key={i}
          style={{ height: v ? `${Math.max(8, (v / max) * 100)}%` : 1 }}
        />
      ))}
    </div>
  )
}

/** The `range` of the URL, 7 days when it names none. */
export const useRange = () => useUrlParam<ErrorRange>('range', '7d', RANGES)

export const useStatus = () =>
  useUrlParam<string>(
    'status',
    'unresolved',
    STATUSES.map(([slug]) => slug),
  )

export function Banner({
  children,
  className,
}: {
  children: ReactNode
  className?: string
}) {
  return (
    <div
      className={cn(
        'flex flex-wrap items-center gap-3 rounded-md border border-tertiary bg-warning px-4 py-3 text-sm text-primary',
        className,
      )}
      role="status"
    >
      <AlertTriangle aria-hidden className="text-warning size-4 shrink-0" />
      {children}
    </div>
  )
}

/** A link to a page outside Imbi. */
export function ExternalA({
  children,
  className,
  href,
}: {
  children: ReactNode
  className?: string
  href: string
}) {
  return (
    <a
      className={cn(
        'text-info inline-flex items-center gap-1 hover:underline',
        className,
      )}
      href={href}
      rel="noreferrer"
      target="_blank"
    >
      {children}
      <ExternalLink className="size-3" />
    </a>
  )
}

export function NotConnected() {
  return (
    <StateCard
      actions={
        <Button asChild variant="outline">
          <Link to={settingsPath('integrations')}>Open integrations</Link>
        </Button>
      }
      icon={Unplug}
      title="No error provider is connected"
    >
      Connect Sentry or PostHog to see the errors of this project here.
    </StateCard>
  )
}

/** The state for a failed call to the provider, by its `error` code. */
export function ProviderError({
  error,
  externalUrl,
  linkPicker,
  onRetry,
  projectName,
  projectSettings,
  provider,
}: {
  error: unknown
  /** The project's page at the provider, when Imbi has its URL. */
  externalUrl?: string
  /** Replaces the settings button of the "not linked" state. */
  linkPicker?: ReactNode
  onRetry: () => void
  projectName: string
  /** Where the project is linked to the provider. */
  projectSettings: string
  provider: string
}) {
  const code = apiErrorCode(error)
  const wait = useCountdown(error)
  const retry = (
    <Button disabled={wait > 0} onClick={onRetry} variant="outline">
      <RefreshCw className="size-4" />
      {wait > 0 ? `Retry in ${wait} s` : 'Retry'}
    </Button>
  )
  if (code === 'not_connected') return <NotConnected />
  if (code === 'not_mapped')
    return (
      <StateCard
        actions={
          linkPicker ?? (
            <Button asChild>
              <Link to={projectSettings}>Open project settings</Link>
            </Button>
          )
        }
        icon={Plug}
        title={`${projectName} is not linked to a ${provider} project`}
      >
        {provider} is connected to this organization. Link the project that
        receives the errors of {projectName}.
      </StateCard>
    )
  const [title, body] = errorText(code, error, provider, wait)
  return (
    <StateCard
      actions={
        <>
          {retry}
          {externalUrl && (code === 'timeout' || code === 'rate_limited') && (
            <Button asChild variant="ghost">
              <a href={externalUrl} rel="noreferrer" target="_blank">
                Open in {provider}
                <ExternalLink className="size-4" />
              </a>
            </Button>
          )}
          {code === 'credentials' && (
            <Button asChild>
              <Link to={settingsPath('integrations')}>Update credentials</Link>
            </Button>
          )}
        </>
      }
      icon={AlertTriangle}
      title={title}
    >
      {body}
    </StateCard>
  )
}

/** A centered card for a state with no table. */
export function StateCard({
  actions,
  children,
  icon: Icon = Bug,
  title,
}: {
  actions?: ReactNode
  children?: ReactNode
  icon?: typeof Bug
  title: string
}) {
  return (
    <Card>
      <CardContent className="flex flex-col items-center gap-2 px-6 py-12 text-center">
        <Icon aria-hidden className="text-tertiary size-6" />
        <div className="text-primary font-medium">{title}</div>
        {children && (
          <div className="text-secondary max-w-xl text-sm">{children}</div>
        )}
        {actions && (
          <div className="mt-2 flex flex-wrap justify-center gap-2">
            {actions}
          </div>
        )}
      </CardContent>
    </Card>
  )
}

function errorText(
  code: string | undefined,
  error: unknown,
  provider: string,
  wait: number,
): [string, string] {
  switch (code) {
    case 'credentials':
      // The message tells a missing key from a rejected one.
      return [
        `Imbi cannot sign in to ${provider}`,
        extractApiErrorDetail(error, 'The provider rejected the credentials'),
      ]
    case 'not_found':
      return [`${provider} does not have this error`, 'It can be deleted.']
    case 'rate_limited':
      return [
        `${provider} limits how often Imbi can read`,
        wait > 0 ? `You can retry in ${wait} seconds.` : 'You can retry now.',
      ]
    case 'timeout':
      return [
        `${provider} did not answer`,
        'Imbi stopped waiting after 10 seconds. Your filters are kept.',
      ]
    default:
      return [
        `${provider} did not answer`,
        extractApiErrorDetail(error, 'The request failed'),
      ]
  }
}

/** The seconds that are left of a rate limit; 0 when the retry is open. */
function useCountdown(error: unknown): number {
  const wait =
    (error as undefined | { data?: { detail?: { retry_after?: number } } })
      ?.data?.detail?.retry_after ?? 0
  const [left, setLeft] = useState(wait)
  useEffect(() => {
    setLeft(wait)
    if (!wait) return
    const end = Date.now() + wait * 1000
    const timer = setInterval(
      () => setLeft(Math.max(0, Math.ceil((end - Date.now()) / 1000))),
      1000,
    )
    return () => clearInterval(timer)
  }, [error, wait])
  return left
}
