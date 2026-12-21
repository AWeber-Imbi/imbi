import { Fragment, type ReactNode } from 'react'

import { Link } from 'react-router-dom'

import { ErrorBanner } from '@/components/ui/error-banner'
import { FieldError } from '@/components/ui/field'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge, type StatusKind } from '@/components/ui/status-badge'
import { sanitizeHttpUrl } from '@/lib/utils'

import { countOf, PROJECT_STATE } from './runs'

/** The colour of each part of the progress bar, by project run state. */
const BAR: Record<string, string> = {
  active: 'bg-(--text-color-info)',
  cancelled: 'bg-(--border-color-secondary)',
  conflict: 'bg-(--text-color-warning)',
  failed: 'bg-(--text-color-danger)',
  interrupted: 'bg-(--text-color-warning)',
  pending: 'bg-(--border-color-tertiary)',
  skipped: 'bg-(--text-color-tertiary)',
  succeeded: 'bg-(--text-color-success)',
}

/** The class of a native select in the swarm pages. */
export const SELECT =
  'border-input bg-background h-9 w-full rounded-md border px-2 text-sm'

/** A breadcrumb: links, then the current page as plain text. */
export function Crumbs({
  current,
  links,
}: {
  current: ReactNode
  links: [string, ReactNode][]
}) {
  return (
    <nav aria-label="Breadcrumb" className="text-secondary flex gap-2 text-sm">
      {links.map(([to, label]) => (
        <Fragment key={to}>
          <Link className="hover:underline" to={to}>
            {label}
          </Link>
          <span aria-hidden="true">/</span>
        </Fragment>
      ))}
      <span className="text-primary">{current}</span>
    </nav>
  )
}

/** Validation errors of the API, announced to screen readers. */
export function ErrorList({ errors }: { errors: string[] }) {
  return <FieldError errors={errors.map((message) => ({ message }))} />
}

/** The page while it loads, or why it did not load. */
export function PageState({
  back,
  backLabel,
  error,
  title,
}: {
  back: string
  backLabel: string
  error: unknown
  title: string
}) {
  return (
    <div className="flex flex-col gap-4 p-8">
      {error ? (
        <>
          <ErrorBanner error={error} title={title} />
          <Link className="text-action text-sm" to={back}>
            {backLabel}
          </Link>
        </>
      ) : (
        <>
          <Sk h={32} r={6} w={320} />
          <Sk h={480} r={12} />
        </>
      )}
    </div>
  )
}

/** A titled part of an editor section. */
export function Part({
  children,
  title,
}: {
  children: ReactNode
  title: string
}) {
  return (
    <section className="flex flex-col gap-3">
      <h3 className="text-sm font-medium">{title}</h3>
      {children}
    </section>
  )
}

/**
 * A link to a pull request. The runner supplies the URL, so only an
 * http(s) URL becomes a link; anything else shows as text.
 */
export function PullRequestLink({
  children,
  url,
}: {
  children?: ReactNode
  url: string
}) {
  const href = sanitizeHttpUrl(url)
  if (!href) return <span className="text-sm">{children ?? url}</span>
  return (
    <a
      className="text-action text-sm hover:underline"
      href={href}
      rel="noreferrer"
      target="_blank"
    >
      {children ?? url}
    </a>
  )
}

/** A bar with one part for each project run state. */
export function RunProgress({ counts }: { counts: Record<string, number> }) {
  const total = Object.values(counts).reduce((a, b) => a + b, 0)
  if (!total) return <span className="text-tertiary text-sm">—</span>
  return (
    <div className="flex w-40 flex-col gap-1">
      <div
        aria-hidden="true"
        className="bg-secondary flex h-1.5 overflow-hidden rounded-full"
      >
        {Object.keys(BAR).map((state) =>
          counts[state] ? (
            <span
              className={BAR[state]}
              key={state}
              style={{ width: `${(counts[state] / total) * 100}%` }}
              title={`${PROJECT_STATE[state].label}: ${counts[state]}`}
            />
          ) : null,
        )}
      </div>
      <span className="text-tertiary font-mono text-[11px]">
        {total - countOf(counts, ['active', 'pending'])} of {total} done
      </span>
      <span className="sr-only">
        {Object.keys(BAR)
          .filter((state) => counts[state])
          .map(
            (state) =>
              `${counts[state]} ${PROJECT_STATE[state].label.toLowerCase()}`,
          )
          .join(', ')}
      </span>
    </div>
  )
}

/** A state from `states`; an unknown state shows as is. */
export function StateBadge({
  state,
  states,
}: {
  state: string
  states: Record<string, { kind: StatusKind; label: string }>
}) {
  const s = states[state] ?? { kind: 'neutral' as const, label: state }
  return <StatusBadge status={s.kind}>{s.label}</StatusBadge>
}
