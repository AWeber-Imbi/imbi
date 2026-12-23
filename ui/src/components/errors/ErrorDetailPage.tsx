import { type ReactNode, useEffect, useMemo, useState } from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ExternalLink, Rocket, Ticket as TicketIcon } from 'lucide-react'
import { toast } from 'sonner'

import {
  type ErrorDeployment,
  type ErrorDetail,
  type ErrorRange,
  type ErrorRef,
  getProjectError,
  getProjectErrorEvent,
  linkProjectErrorTicket,
} from '@/api/errors'
import { getReleaseHistory } from '@/api/releases'
import { useTicketHref } from '@/components/agents/agentsNav'
import { NewTaskDialog } from '@/components/agents/NewTaskDialog'
import { errorMessage } from '@/components/agents/taskQueries'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Sk } from '@/components/ui/skeleton'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { usePageTitle } from '@/hooks/usePageTitle'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { formatCount } from '@/lib/formatCount'
import { absTime, formatDate } from '@/lib/formatDate'
import { projectPath } from '@/lib/project-path'
import type { Project } from '@/types'

import { releaseLinks, trendSentence } from './errorLinks'
import {
  Banner,
  ExternalA,
  ProviderError,
  providerName,
  RANGE_LABEL,
  RangeControl,
  StateBadge,
  StateCard,
  titleCase,
  useRange,
} from './errorParts'
import { ticketPrefill } from './errorTicket'
import { LinkProject } from './LinkProject'
import { SampleEvent } from './SampleEvent'
import { StackTrace } from './StackTrace'

const SECTIONS = [
  ['trend', 'Trend'],
  ['stack', 'Stack trace'],
  ['event', 'Sample event'],
  ['where', 'Where and who'],
  ['analysis', 'Analysis'],
] as const

const SELECTORS = ['recommended', 'latest', 'oldest']

const HOUR = 60 * 60 * 1000

/** The text for an error that started less than 1 hour after a deploy. */
export function firstSeenText(
  firstSeen: null | string | undefined,
  deployment: ErrorDeployment | null | undefined,
): null | string {
  if (!firstSeen || !deployment) return null
  const gap = Date.parse(firstSeen) - Date.parse(deployment.time)
  const minutes = Math.round(gap / 60_000)
  return `First seen ${minutes} min after ${deployment.version ?? 'a deployment'} reached ${deployment.environment}.`
}

function Breakdowns({ detail }: { detail: ErrorDetail }) {
  if (!detail.breakdowns.length)
    return (
      <p className="text-secondary text-sm">The provider sent no breakdowns.</p>
    )
  return (
    <div className="grid gap-5 md:grid-cols-2">
      {detail.breakdowns.map((b) => {
        const total = b.total || detail.events || 1
        return (
          <div key={b.title}>
            <h3 className="text-primary mb-1 text-sm font-medium">{b.title}</h3>
            <ul className="space-y-1 text-sm">
              {b.values.map((v) => (
                <li className="flex justify-between gap-3" key={v.value}>
                  <span className="truncate">{v.value}</span>
                  <span className="text-secondary shrink-0 tabular-nums">
                    {Math.min(100, Math.round((v.count / total) * 100))}% ·{' '}
                    {formatCount(v.count)}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )
      })}
    </div>
  )
}

function Section({
  children,
  id,
  title,
}: {
  children: ReactNode
  id: string
  title: string
}) {
  return (
    <section aria-labelledby={`${id}-title`} id={id}>
      <Card>
        <CardContent className="space-y-3 p-5">
          <h2 className="text-primary font-medium" id={`${id}-title`}>
            {title}
          </h2>
          {children}
        </CardContent>
      </Card>
    </section>
  )
}

function TrendChart({
  compare,
  deployments,
  deploymentsHref,
  detail,
  firstSeenAfter,
}: {
  compare?: { label: string; url: string }
  deployments: ErrorDeployment[]
  deploymentsHref: string
  detail: ErrorDetail
  firstSeenAfter?: ErrorDeployment | null
}) {
  const buckets = detail.buckets
  if (!buckets.length)
    return (
      <p className="text-secondary text-sm">
        There is no trend for this range.
      </p>
    )
  const max = Math.max(1, ...buckets.map((b) => b.count))
  const start = Date.parse(buckets[0].time)
  const step =
    buckets.length > 1 ? Date.parse(buckets[1].time) - start : HOUR * 24
  const span = buckets.length * step
  const first = firstSeenText(detail.first_seen, firstSeenAfter)
  const sentence = trendSentence(buckets.map((b) => b.count))
  return (
    <>
      {sentence && <p className="text-secondary text-sm">{sentence}</p>}
      <div
        aria-label={`Events over time, at most ${max} in one interval`}
        className="relative flex h-32 items-end gap-px"
        role="img"
      >
        {buckets.map((b) => (
          <span
            className="bg-action flex-1 rounded-t-[1px]"
            key={b.time}
            style={{ height: b.count ? `${(b.count / max) * 100}%` : 1 }}
            title={`${b.count} events, ${absTime(b.time)}`}
          />
        ))}
        {deployments.map((d) => {
          const at = (Date.parse(d.time) - start) / span
          return at < 0 || at > 1 ? null : (
            <span
              className="border-secondary absolute inset-y-0 border-l border-dashed"
              key={`${d.environment}:${d.time}`}
              style={{ left: `${at * 100}%` }}
              title={`${d.version ?? 'Deployment'} to ${d.environment}`}
            />
          )
        })}
      </div>
      <div className="text-tertiary flex justify-between text-xs">
        <span>{formatDate(buckets[0].time)}</span>
        <span>{formatDate(buckets[buckets.length - 1].time)}</span>
      </div>
      {deployments.length > 0 && (
        <ul className="flex flex-wrap gap-2 text-xs">
          {deployments.map((d) => (
            <li
              className="text-secondary flex items-center gap-1"
              key={`${d.environment}:${d.time}`}
            >
              <Rocket aria-hidden className="size-3" />
              <Link
                className="text-info hover:underline"
                to={`${deploymentsHref}?env=${encodeURIComponent(d.environment)}`}
              >
                {d.version ?? 'Deployment'} to {d.environment}
              </Link>
              , <RelativeTime value={d.time} />
            </li>
          ))}
        </ul>
      )}
      {first && <p className="text-primary text-sm">{first}</p>}
      {compare && (
        <p className="text-sm">
          <ExternalA href={compare.url}>{compare.label}</ExternalA>
        </p>
      )}
    </>
  )
}

const SUMMARY = [
  ['what_happened', 'What happened'],
  ['likely_cause', 'Likely cause'],
  ['who_is_affected', 'Who is affected'],
  ['next_step', 'Next step'],
] as const

interface Props {
  environment: string
  errorId: string
  project: Project
  source: string
}

// fallow-ignore-next-line complexity
export function ErrorDetailPage({
  environment,
  errorId,
  project,
  source,
}: Props) {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const canRead = useHasPermission('error:read', orgSlug)
  const canCreate = useHasPermission('ticket:create', orgSlug)
  const ticketHref = useTicketHref()
  const queryClient = useQueryClient()
  const [range, setRange] = useRange()
  const [params] = useSearchParams()
  const [, patch] = useUrlPatch()
  const eventId = params.get('eventId')
  const selector =
    SELECTORS.find((s) => s === params.get('event')) ?? 'recommended'
  const section = params.get('section')

  const ref: ErrorRef = useMemo(
    () => ({ environment, errorId, orgSlug, projectId: project.id, source }),
    [environment, errorId, orgSlug, project.id, source],
  )
  const detailKey = ['projectError', ref, range]
  const query = useQuery({
    enabled: canRead && !!orgSlug,
    queryFn: ({ signal }) => getProjectError(ref, range, signal),
    queryKey: detailKey,
    refetchOnWindowFocus: false,
    retry: false,
  })
  const event = useQuery<Awaited<ReturnType<typeof getProjectErrorEvent>>>({
    enabled: canRead && !!orgSlug,
    // The URL takes the id of the shown event. That changes the query key,
    // and the blocks must not reload and lose what the person opened.
    placeholderData: (previous) =>
      previous && previous.id === eventId ? previous : undefined,
    queryFn: ({ signal }) =>
      getProjectErrorEvent(ref, eventId ?? selector, signal),
    queryKey: ['projectErrorEvent', ref, eventId ?? selector],
    refetchOnWindowFocus: false,
    retry: false,
    staleTime: 5 * 60_000,
  })
  const data = query.data
  const detail = data?.detail
  // Without the permission to read releases, there are just no links.
  const history = useQuery({
    enabled: !!orgSlug && !!detail?.first_release,
    queryFn: ({ signal }) => getReleaseHistory(orgSlug, project.id, signal),
    queryKey: ['releaseHistory', orgSlug, project.id],
    retry: false,
  })
  const firstRelease = releaseLinks(history.data ?? [], detail?.first_release)
  const release = (name: string, url?: string) =>
    url ? (
      <>
        in release <ExternalA href={url}>{name}</ExternalA>
      </>
    ) : (
      `in release ${name}`
    )
  usePageTitle(detail?.title ?? 'Error')

  // "Latest" changes, so the URL keeps the id of the event it shows.
  const loadedId = event.data?.id
  useEffect(() => {
    // Wait for a refresh, or "Latest" would pin the cached event.
    if (!loadedId || eventId === loadedId || event.isFetching) return
    if (!/^[A-Za-z0-9_-]{1,128}$/.test(loadedId)) return
    queryClient.setQueryData(['projectErrorEvent', ref, loadedId], event.data)
    patch({ eventId: loadedId })
  }, [loadedId, eventId, event.data, event.isFetching, patch, queryClient, ref])

  // A ticket that was made but not linked. The person retries the link,
  // and does not make a second ticket.
  const [unlinked, setUnlinked] = useState<{ key: string; ref: ErrorRef }>()
  const pending = unlinked?.ref === ref ? unlinked.key : undefined
  const linkTicket = async (key: string) => {
    try {
      const link = await linkProjectErrorTicket(ref, key)
      queryClient.setQueryData(
        detailKey,
        (old: typeof data) => old && { ...old, ticket: link },
      )
      setUnlinked(undefined)
      toast.success(`Ticket ${key} created`)
    } catch (err) {
      setUnlinked({ key, ref })
      toast.error(
        `${key} was created, but not linked: ${errorMessage(err as Error)}`,
      )
    }
  }

  const loaded = !!detail
  useEffect(() => {
    if (section && loaded)
      document.getElementById(section)?.scrollIntoView?.({ block: 'start' })
  }, [section, loaded])

  const back = `${projectPath(project, 'errors')}?source=${encodeURIComponent(source)}`
  const provider = providerName(data?.provider ?? source)
  const ticketOpen =
    params.get('ticket') === 'new' &&
    canCreate &&
    !!data &&
    !data.ticket &&
    !pending &&
    !event.isPending

  const absent = detail
    ? [
        event.data &&
          !event.data.redacted &&
          !event.data.sections?.some((s) => s.title === 'Request') &&
          'request',
        event.data &&
          !event.data.redacted &&
          !event.data.replays?.length &&
          'session replay',
        !detail.linked_issues.length && 'linked issues',
      ].filter(Boolean)
    : []

  if (!canRead)
    return (
      <div className="p-8">
        <StateCard title="You cannot see errors">
          Ask an organization admin for{' '}
          <code className="font-mono">error:read</code>.
        </StateCard>
      </div>
    )

  return (
    <div className="space-y-4 p-8">
      <nav
        aria-label="Breadcrumb"
        className="text-secondary flex flex-wrap items-center gap-1.5 text-sm"
      >
        <Link className="hover:text-primary" to="/projects">
          Projects
        </Link>
        <span aria-hidden>›</span>
        <Link className="hover:text-primary" to={projectPath(project)}>
          {project.name}
        </Link>
        <span aria-hidden>›</span>
        <Link className="hover:text-primary" to={back}>
          Errors
        </Link>
        <span aria-hidden>›</span>
        <span className="text-primary">{detail?.short_id ?? errorId}</span>
      </nav>

      {query.isError ? (
        <ProviderError
          error={query.error}
          externalUrl={project.links?.[source]}
          linkPicker={
            <LinkProject
              orgSlug={orgSlug}
              projectId={project.id}
              projectSettings={projectPath(project, 'settings')}
              projectSlug={project.slug}
              source={source}
            />
          }
          onRetry={() => void query.refetch()}
          projectName={project.name}
          projectSettings={projectPath(project, 'settings')}
          provider={provider}
        />
      ) : !detail ? (
        <div aria-busy className="space-y-3">
          <Sk h={28} w="60%" />
          <Sk h={14} w="40%" />
          <Sk h={80} w="100%" />
        </div>
      ) : (
        <>
          <header className="space-y-2">
            <h1 className="text-primary text-2xl font-semibold wrap-break-word">
              {detail.title}
            </h1>
            <div className="text-secondary font-mono text-sm">
              {detail.location}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="neutral">{titleCase(detail.status)}</Badge>
              {detail.substatus && <StateBadge row={detail} />}
              {detail.severity && (
                <Badge variant="neutral">
                  {titleCase(detail.severity)}{' '}
                  {data.provider === 'posthog' ? 'severity' : 'priority'}
                </Badge>
              )}
              {detail.level && (
                <Badge variant="neutral">{titleCase(detail.level)} level</Badge>
              )}
              {detail.handled === false && (
                <Badge variant="danger">Unhandled</Badge>
              )}
              <div className="ml-auto flex gap-2">
                <Button asChild variant="outline">
                  <a href={detail.url} rel="noreferrer" target="_blank">
                    Open in {provider}
                    <ExternalLink className="size-4" />
                  </a>
                </Button>
                {data.ticket ? (
                  <Button asChild>
                    <Link
                      to={ticketHref(
                        orgSlug,
                        data.ticket.key ?? data.ticket.id,
                      )}
                    >
                      <TicketIcon className="size-4" />
                      Open ticket {data.ticket.key}
                    </Link>
                  </Button>
                ) : pending ? (
                  <>
                    <Button asChild variant="outline">
                      <Link to={ticketHref(orgSlug, pending)}>
                        Open ticket {pending}
                      </Link>
                    </Button>
                    <Button onClick={() => void linkTicket(pending)}>
                      Retry link
                    </Button>
                  </>
                ) : (
                  canCreate && (
                    <Button onClick={() => patch({ ticket: 'new' })}>
                      <TicketIcon className="size-4" />
                      Create a ticket
                    </Button>
                  )
                )}
              </div>
            </div>
          </header>

          <dl className="grid grid-cols-2 gap-3 md:grid-cols-3 lg:grid-cols-6">
            {(
              [
                [
                  'Events',
                  formatCount(detail.events),
                  `in ${RANGE_LABEL[range]}`,
                ],
                detail.users != null && [
                  'Users',
                  formatCount(detail.users),
                  '',
                ],
                detail.sessions != null && [
                  'Sessions',
                  formatCount(detail.sessions),
                  `in ${RANGE_LABEL[range]}`,
                ],
                [
                  'First seen',
                  <RelativeTime key="f" value={detail.first_seen} />,
                  detail.first_release &&
                    release(detail.first_release, firstRelease.url),
                ],
                [
                  'Last seen',
                  <RelativeTime key="l" value={detail.last_seen} />,
                  detail.latest_release &&
                    `in release ${detail.latest_release}`,
                ],
                ['Assignee', detail.assignee ?? 'No one', `in ${provider}`],
              ] as const
            ).map(
              (fact) =>
                fact && (
                  <div
                    className="border-tertiary bg-primary rounded-lg border p-3"
                    key={fact[0]}
                  >
                    <dt className="text-overline text-tertiary uppercase">
                      {fact[0]}
                    </dt>
                    <dd className="text-primary text-lg">{fact[1]}</dd>
                    <dd className="text-secondary text-xs">{fact[2]}</dd>
                  </div>
                ),
            )}
          </dl>
          {detail.notes.map((note) => (
            <p className="text-secondary text-xs" key={note}>
              {note}
            </p>
          ))}
        </>
      )}

      {!query.isError && (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <nav aria-label="Sections" className="flex flex-wrap gap-1">
              {SECTIONS.map(([id, label]) => (
                <Button
                  aria-current={section === id ? 'location' : undefined}
                  key={id}
                  onClick={() => {
                    patch({ section: id })
                    document
                      .getElementById(id)
                      ?.scrollIntoView?.({ block: 'start' })
                  }}
                  size="sm"
                  variant={section === id ? 'secondary' : 'ghost'}
                >
                  {label}
                </Button>
              ))}
            </nav>
            <div className="ml-auto flex items-center gap-1">
              {['Resolve', 'Mute', 'Assign', 'Set priority'].map((label) => (
                <Button disabled key={label} size="sm" variant="outline">
                  {label}
                </Button>
              ))}
              <Badge variant="secondary">Soon</Badge>
            </div>
          </div>

          <Section id="trend" title="Trend">
            <RangeControl
              onChange={(r: ErrorRange) => setRange(r)}
              value={range}
            />
            {detail ? (
              <TrendChart
                compare={firstRelease.compare}
                deployments={data.deployments}
                deploymentsHref={projectPath(project, 'deployments')}
                detail={detail}
                firstSeenAfter={data.first_seen_after}
              />
            ) : (
              <Sk h={128} w="100%" />
            )}
          </Section>

          {event.data?.missing_symbols && (
            <Banner>
              <span>{event.data.missing_symbols}</span>
              <span className="ml-auto">
                <ExternalA
                  href={
                    data?.provider === 'posthog'
                      ? 'https://posthog.com/docs/error-tracking/upload-source-maps'
                      : 'https://docs.sentry.io/platforms/javascript/sourcemaps/'
                  }
                >
                  How to upload
                </ExternalA>
              </span>
            </Banner>
          )}

          <Section id="stack" title="Stack trace">
            {event.data ? (
              <StackTrace
                commit={detail?.commit}
                event={event.data}
                repository={detail?.repository_url}
              />
            ) : event.isError ? null : (
              <div aria-busy className="space-y-2">
                <Sk h={80} w="100%" />
                <p className="text-secondary text-xs">
                  Reading the sample event from {provider}
                </p>
              </div>
            )}
            {event.isError && (
              <ProviderError
                error={event.error}
                onRetry={() => void event.refetch()}
                projectName={project.name}
                projectSettings={projectPath(project, 'settings')}
                provider={provider}
              />
            )}
          </Section>

          <Section id="event" title="Sample event">
            <SegmentedControl
              aria-label="Event"
              onValueChange={(v) =>
                patch({
                  event: v === 'recommended' ? null : v,
                  eventId: null,
                  open: null,
                })
              }
              // A linked event id can be none of the three.
              value={params.get('event') || !eventId ? selector : 'recommended'}
            >
              {SELECTORS.map((s) => (
                <SegmentedControlItem key={s} value={s}>
                  {titleCase(s)}
                </SegmentedControlItem>
              ))}
            </SegmentedControl>
            {event.data ? (
              <SampleEvent event={event.data} />
            ) : (
              !event.isError && <Sk h={80} w="100%" />
            )}
          </Section>

          <Section id="where" title="Where and who">
            {detail ? <Breakdowns detail={detail} /> : <Sk h={80} w="100%" />}
          </Section>

          <Section id="analysis" title="Analysis">
            {detail ? (
              <Analysis detail={detail} provider={provider} />
            ) : (
              <Sk h={40} w="100%" />
            )}
          </Section>

          {absent.length > 0 && (
            <p className="text-tertiary text-xs">
              {provider} sent no {absent.join(', ')} for this error.
            </p>
          )}
        </>
      )}

      {ticketOpen && (
        <NewTaskDialog
          isOpen
          onClose={() => patch({ ticket: null })}
          onCreated={(ticket) => linkTicket(ticket.short_id)}
          prefill={ticketPrefill({
            detail: data.detail,
            errorUrl: `${window.location.origin}${window.location.pathname}${
              loadedId ? `?eventId=${encodeURIComponent(loadedId)}` : ''
            }`,
            event: event.data,
            provider,
            range: RANGE_LABEL[range],
            team: project.team.slug,
          })}
          projectId={project.id}
          projectName={project.name}
        />
      )}
    </div>
  )
}

function Analysis({
  detail,
  provider,
}: {
  detail: ErrorDetail
  provider: string
}) {
  const { activity, linked_issues, summary } = detail
  return (
    <div className="space-y-4 text-sm">
      {summary && (
        <div>
          <h3 className="text-primary font-medium">AI summary</h3>
          <p className="text-secondary text-xs">
            Written by {provider}. A guess, not a fact.
          </p>
          <dl className="mt-2 space-y-2">
            {SUMMARY.map(([key, label]) =>
              summary[key] ? (
                <div key={key}>
                  <dt className="text-secondary">{label}</dt>
                  <dd>{summary[key]}</dd>
                </div>
              ) : null,
            )}
          </dl>
        </div>
      )}
      {linked_issues.length > 0 && (
        <div>
          <h3 className="text-primary mb-1 font-medium">
            Linked issues and pull requests
          </h3>
          <ul className="space-y-1">
            {linked_issues.map((l) => (
              <li key={l.url}>
                <ExternalA href={l.url}>{l.title}</ExternalA>
              </li>
            ))}
          </ul>
        </div>
      )}
      {activity.length > 0 && (
        <div>
          <h3 className="text-primary mb-1 font-medium">Activity</h3>
          <ul className="space-y-1">
            {activity.map((a) => (
              <li className="flex justify-between gap-3" key={a.time + a.text}>
                <span>{[a.actor, a.text].filter(Boolean).join(': ')}</span>
                <RelativeTime className="text-secondary" value={a.time} />
              </li>
            ))}
          </ul>
        </div>
      )}
      {!summary && !linked_issues.length && !activity.length && (
        <p className="text-secondary">
          {provider} sent no analysis or activity.
        </p>
      )}
    </div>
  )
}
