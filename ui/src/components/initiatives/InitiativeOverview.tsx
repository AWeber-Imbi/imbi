import type { ReactNode } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { listInitiativeEvents } from '@/api/endpoints'
import { useAgentList } from '@/components/agents/agentQueries'
import { agentsPath } from '@/components/agents/agentsNav'
import { teamPath } from '@/components/teams/parts'
import { Card } from '@/components/ui/card'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { RichMarkdown } from '@/components/ui/rich-markdown'
import { StatCard } from '@/components/ui/stat-card'
import { UserIdentity } from '@/components/ui/user-identity'
import { useTeams } from '@/hooks/useOrgResources'
import { formatDate } from '@/lib/formatDate'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeEvent } from '@/types'

import { initiativePath, progressOf } from './initiativeData'
import { HealthBadge, LevelBadge, StatusOf } from './parts'

const VERBS: Record<string, string> = {
  created: 'made the initiative',
  dependency_added: 'made it wait on',
  dependency_removed: 'removed the wait on',
}

/** What the initiative is, who takes its work, and its latest changes. */
export function InitiativeOverview({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const { data: teams = [] } = useTeams(orgSlug)
  const { data: agents = [] } = useAgentList(orgSlug)
  const { assignees, depends_on: waitsOn, roles = {} } = initiative
  const taking = [
    ...(assignees?.teams ?? []).map((slug) => (
      <Link className="text-info" key={`t:${slug}`} to={teamPath(slug)}>
        {teams.find((t) => t.slug === slug)?.name ?? slug}
      </Link>
    )),
    ...(assignees?.agents ?? []).map((slug) => (
      <Link
        className="text-info"
        key={`a:${slug}`}
        to={agentsPath('manage', slug)}
      >
        {agents.find((a) => a.slug === slug)?.name ?? slug}
      </Link>
    )),
    ...(assignees?.people ?? []).map((email) => (
      <UserIdentity email={email} key={`p:${email}`} size="small" />
    )),
  ]
  const facts: [string, ReactNode][] = [
    ['Status', <StatusOf key="status" status={initiative.status} />],
    ['Level', <LevelBadge key="level" level={initiative.level} />],
    ['Kind', initiative.kind === 'stream' ? 'Stream' : 'Bounded'],
    [
      'Health',
      <HealthBadge
        capReached={initiative.cap_reached}
        health={initiative.health}
        key="health"
      />,
    ],
    ['Start', formatDate(initiative.start_date)],
    ['Target', formatDate(initiative.target_date)],
  ]
  return (
    <div className="flex flex-col gap-6">
      <div className="grid gap-4 sm:grid-cols-3">
        <StatCard
          label="Progress"
          value={initiative.tickets ? `${progressOf(initiative)}%` : '—'}
        />
        <StatCard
          label="Open tickets"
          value={String(initiative.open_tickets)}
        />
        <StatCard label="All tickets" value={String(initiative.tickets)} />
      </div>
      <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(16rem,1fr)]">
        <Section title="Description">
          {initiative.description ? (
            <div className="document-markdown max-w-3xl text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
              <RichMarkdown>{initiative.description}</RichMarkdown>
            </div>
          ) : (
            <p className="text-tertiary text-sm">No description.</p>
          )}
        </Section>
        <Section title="Details">
          <dl className="flex flex-col gap-3 text-sm">
            {facts.map(([name, value]) => (
              <div
                className="flex items-center justify-between gap-4"
                key={name}
              >
                <dt className="text-tertiary">{name}</dt>
                <dd>{value}</dd>
              </div>
            ))}
            <Stack title="Taken by">{taking}</Stack>
            <Stack title="Roles">
              {Object.entries(roles).map(([role, email]) => (
                <span className="flex items-center gap-2" key={role}>
                  <span className="text-secondary">{role}</span>
                  <UserIdentity email={email} size="small" />
                </span>
              ))}
            </Stack>
            <Stack title="Waits on">
              {waitsOn.map((i) => (
                <span className="flex items-center gap-2" key={i.key}>
                  <Link className="text-info" to={initiativePath(i.key)}>
                    {i.name}
                  </Link>
                  <StatusOf status={i.status} />
                </span>
              ))}
            </Stack>
          </dl>
        </Section>
      </div>
      <Activity initiativeKey={initiative.key} orgSlug={orgSlug} />
    </div>
  )
}

function Activity({
  initiativeKey,
  orgSlug,
}: {
  initiativeKey: string
  orgSlug: string
}) {
  const { data, error } = useQuery({
    queryFn: ({ signal }) =>
      listInitiativeEvents(orgSlug, initiativeKey, signal),
    queryKey: queryKeys.initiatives(orgSlug, initiativeKey, 'events'),
  })
  if (error) return <ErrorBanner error={error} title="Failed to load changes" />
  return (
    <Section title="Latest changes">
      <ul className="flex flex-col gap-2 text-sm">
        {(data ?? []).map((event) => (
          <li className="flex items-baseline gap-2" key={event.id}>
            <span className="min-w-0 flex-1">
              <span className="text-secondary">{event.actor}</span>{' '}
              {describe(event)}
            </span>
            <RelativeTime
              className="text-tertiary shrink-0 text-xs"
              value={event.created_at}
            />
          </li>
        ))}
      </ul>
    </Section>
  )
}

function describe({ changes, type }: InitiativeEvent): string {
  const fields = Object.entries(changes) as [
    string,
    { from: unknown; to: unknown },
  ][]
  if (type === 'created') return VERBS.created
  if (type in VERBS)
    return `${VERBS[type]} ${fields.map(([, c]) => String(c.to ?? c.from)).join(', ')}`
  return `changed ${fields
    .map(([name, { from, to }]) =>
      // Only a short value says something in one line.
      [from, to].every((v) => v === null || String(v).length <= 40) &&
      typeof to !== 'object'
        ? `${name.replace('_', ' ')} from ${from ?? 'none'} to ${to ?? 'none'}`
        : name.replace('_', ' '),
    )
    .join(', ')}`
}

function Section({ children, title }: { children: ReactNode; title: string }) {
  return (
    <Card className="p-5">
      <h2 className="text-overline text-tertiary mb-4 uppercase">{title}</h2>
      {children}
    </Card>
  )
}

function Stack({ children, title }: { children: ReactNode[]; title: string }) {
  return (
    <div className="border-tertiary flex flex-col gap-1.5 border-t pt-3">
      <dt className="text-tertiary">{title}</dt>
      <dd className="flex flex-col items-start gap-1.5">
        {children.length ? children : '—'}
      </dd>
    </div>
  )
}
