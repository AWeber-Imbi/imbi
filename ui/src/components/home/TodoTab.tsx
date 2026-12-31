import { type ReactNode, useState } from 'react'

import { Link } from 'react-router-dom'

import { ticketsPath } from '@/components/agents/agentsNav'
import { ProgressNote } from '@/components/agents/ProgressNote'
import { formatElapsed, statusLabel } from '@/components/agents/taskEvents'
import { initiativePath } from '@/components/initiatives/initiativeData'
import { ProposalBody } from '@/components/initiatives/proposalParts'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { SummaryChips } from '@/components/ui/summary-chips'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { useAuth } from '@/hooks/useAuth'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUrlParam } from '@/hooks/useUrlParam'
import { useUserDisplayNames } from '@/hooks/useUserDisplayNames'
import { plural } from '@/lib/plural'
import { cn } from '@/lib/utils'
import type { TicketTodoItem, TodoProposal, WorkNext } from '@/types'

import { useHandedOffTickets, useTodo, useWorkNext } from './queries'
import { RankPanel } from './RankPanel'
import { HandedOffActions, TodoActions, WorkNextAction } from './TodoActions'
import {
  formatWait,
  formatWaitLong,
  handedOff,
  handoffLine,
  isLate,
  isProposal,
  isUrgent,
  logWidth,
  mixRows,
  overLabel,
  returnLabel,
  type Stage,
  STAGE_ORDER,
  STAGES,
  targetsLine,
  todoLine,
  type TodoRow,
  urgentLabel,
} from './todoMath'

const DAY_MS = 86_400_000
const head =
  'text-overline text-tertiary bg-secondary border-border h-auto border-b px-2.5 py-2 text-left font-medium uppercase'

/** Home › To do: the tickets that wait on the user, in order. */
export function TodoTab({ orgSlug }: { orgSlug: string }) {
  const canRead = useHasPermission('ticket:read', orgSlug)
  const { user } = useAuth()
  const me = user?.email?.toLowerCase() ?? ''
  const todo = useTodo(orgSlug, canRead)
  const owned = useHandedOffTickets(orgSlug, canRead)
  // A late ticket comes first; only then is there time for other work.
  const late =
    !todo.data ||
    todo.data.tickets.some(isLate) ||
    (todo.data.proposals ?? []).some(isLate)
  const workNext = useWorkNext(orgSlug, canRead && !late)
  const [stage, setStage] = useUrlParam<'all' | Stage>('stage', 'all', [
    'all',
    ...STAGE_ORDER,
  ])
  const [ranking, setRanking] = useState<null | string>(null)

  if (!canRead)
    return (
      <p className="text-tertiary text-sm">
        You do not have permission to read tickets.
      </p>
    )
  if (todo.error)
    return <ErrorBanner error={todo.error} title="Failed to load To do" />
  if (!todo.data) return <p className="text-tertiary text-sm">Loading…</p>

  const active = todo.data.tickets.filter((t) => t.stage !== 'held')
  const held = todo.data.tickets.filter((t) => t.stage === 'held')
  const proposals = todo.data.proposals ?? []
  const mixed = mixRows(active, proposals)
  const [next, ...rest] = mixed
  const counts = { all: rest.length } as Record<'all' | Stage, number>
  for (const s of STAGE_ORDER)
    counts[s] = rest.filter((r) => r.stage === s).length
  const rows = rest.filter((r) => stage === 'all' || r.stage === stage)
  const others = handedOff(
    owned.data ?? [],
    new Set(todo.data.tickets.map((t) => t.short_id)),
  )
  const rankPanel = (t: TicketTodoItem) =>
    ranking === t.short_id ? (
      <RankPanel onClose={() => setRanking(null)} orgSlug={orgSlug} t={t} />
    ) : null
  const toggleRank = (id: string) => () =>
    setRanking((r) => (r === id ? null : id))

  return (
    <section aria-label="To do" className="flex flex-col gap-4">
      <p className="text-secondary text-base">
        {mixed.length === 0 ? (
          <strong className="text-primary font-medium">
            Nothing waits on you.
          </strong>
        ) : (
          <>
            <strong className="text-primary font-medium">
              {plural(
                mixed.length,
                proposals.length
                  ? { one: '# item waits', other: '# items wait' }
                  : { one: '# ticket waits', other: '# tickets wait' },
              )}{' '}
              on you,
            </strong>{' '}
            in the order to do them: urgent first, then by how far each is past
            its target time.
          </>
        )}
      </p>

      {next && (
        <>
          <p className="text-overline text-tertiary -mb-1 uppercase">Do next</p>
          {isProposal(next) ? (
            <DecideNext key={next.id} orgSlug={orgSlug} p={next} />
          ) : (
            <DoNext
              me={me}
              onRank={toggleRank(next.short_id)}
              orgSlug={orgSlug}
              rank={rankPanel(next)}
              t={next}
            />
          )}
        </>
      )}

      {!late && workNext.data?.ticket && (
        <WorkNextLine orgSlug={orgSlug} t={workNext.data.ticket} />
      )}

      {rest.length > 0 && (
        <>
          <div className="mt-2 flex flex-wrap items-center gap-x-3.5 gap-y-2.5">
            <p className="text-overline text-tertiary uppercase">Then</p>
            <Filters counts={counts} onPick={setStage} value={stage} />
            <span className="text-tertiary ml-auto text-[12.5px]">
              Targets: {targetsLine(todo.data.targets)}
            </span>
          </div>
          <div className="border-border bg-card overflow-x-auto rounded-lg border">
            <Table className="w-full min-w-275 border-collapse text-[13.5px]">
              <TableHeader>
                <TableRow className="border-0 hover:bg-transparent">
                  <TableHead className={`${head} w-10 pl-4.5 text-right`}>
                    #
                  </TableHead>
                  <TableHead className={`${head} w-32`}>Waited</TableHead>
                  <TableHead className={`${head} w-28`}>Action</TableHead>
                  <TableHead className={`${head} w-[28%]`}>Item</TableHead>
                  <TableHead className={head}>What to do</TableHead>
                  <TableHead className={`${head} w-82.5 pr-4.5 text-right`}>
                    Actions
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((t) =>
                  isProposal(t) ? (
                    <ThenRow
                      actions={
                        <div className="flex justify-end">
                          <Button
                            aria-expanded={ranking === t.id}
                            onClick={toggleRank(t.id)}
                            size="sm"
                            variant="outline"
                          >
                            {ranking === t.id ? 'Close' : 'Decide'}
                          </Button>
                        </div>
                      }
                      key={t.id}
                      panel={
                        ranking === t.id && (
                          <div className="flex flex-col gap-3">
                            <ProposalBody
                              initiative={{ key: t.initiative }}
                              orgSlug={orgSlug}
                              proposal={t}
                            />
                          </div>
                        )
                      }
                      position={rest.indexOf(t) + 2}
                      row={t}
                      title={
                        <>
                          <ProposalTitle p={t} />
                          <InitiativeMeta p={t} />
                        </>
                      }
                      what={
                        <div className="text-secondary">
                          The PM agent proposes{' '}
                          {plural(t.actions.length, {
                            one: '# action',
                            other: '# actions',
                          })}
                          .
                        </div>
                      }
                    />
                  ) : (
                    <ThenRow
                      actions={
                        <TodoActions
                          onRank={toggleRank(t.short_id)}
                          orgSlug={orgSlug}
                          t={t}
                        />
                      }
                      key={t.short_id}
                      panel={rankPanel(t)}
                      position={rest.indexOf(t) + 2}
                      row={t}
                      title={
                        <>
                          <TicketTitle orgSlug={orgSlug} t={t} />
                          <SummaryChips
                            className="ml-1.5 align-text-bottom"
                            fields={t.summary_fields}
                          />
                          <Meta orgSlug={orgSlug} t={t} />
                        </>
                      }
                      what={<WhatToDo me={me} orgSlug={orgSlug} t={t} />}
                    />
                  ),
                )}
              </TableBody>
            </Table>
          </div>
        </>
      )}

      {held.length > 0 && (
        <TableCard
          count={held.length}
          note="A gating prerequisite closed without releasing these."
          title="Held"
        >
          <TableBody>
            {held.map((t) => (
              <TableRow
                className="border-border border-t border-b-0 first:border-t-0"
                key={t.short_id}
              >
                <TableCell className="w-32 p-0 py-2.5 pl-4.5 align-[inherit]">
                  <Waited t={t} />
                </TableCell>
                <TableCell className="p-0 p-2.5 align-[inherit]">
                  <TicketTitle orgSlug={orgSlug} t={t} />
                  <SummaryChips
                    className="ml-1.5 align-text-bottom"
                    fields={t.summary_fields}
                  />
                  <Meta orgSlug={orgSlug} t={t} />
                </TableCell>
                <TableCell className="p-0 py-2.5 pr-4.5 align-[inherit]">
                  <TodoActions onRank={() => {}} orgSlug={orgSlug} t={t} />
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </TableCard>
      )}

      {others.length > 0 && (
        <>
          <p className="text-overline text-tertiary mt-3 -mb-1 uppercase">
            Not your turn
          </p>
          <TableCard
            count={others.length}
            note="Your tickets that someone or something else has now."
            title="Handed off"
          >
            <TableHeader>
              <TableRow className="border-0 hover:bg-transparent">
                <TableHead className={`${head} w-28 pl-4.5`}>Where</TableHead>
                <TableHead className={`${head} w-[30%]`}>Ticket</TableHead>
                <TableHead className={head}>With</TableHead>
                <TableHead className={`${head} w-24 text-right`}>
                  Updated
                </TableHead>
                <TableHead className={`${head} w-52 pr-4.5 text-right`}>
                  Actions
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {others.map(({ group, ticket: t }, i) => (
                <TableRow
                  className="border-border border-t border-b-0 first:border-t-0"
                  key={t.short_id}
                >
                  <TableCell className="text-secondary p-0 py-2.5 pl-4.5 align-[inherit]">
                    {others[i - 1]?.group === group ? '' : group}
                  </TableCell>
                  <TableCell className="p-0 p-2.5 align-[inherit]">
                    <TicketTitle orgSlug={orgSlug} t={t} />
                    <SummaryChips
                      className="ml-1.5 align-text-bottom"
                      fields={t.summary_fields}
                    />
                    <div className="text-tertiary text-xs">
                      <Link
                        className="font-mono hover:underline"
                        to={ticketsPath(orgSlug, t.short_id)}
                      >
                        {t.short_id}
                      </Link>
                      {t.projects[0] &&
                        ` · ${t.projects.map((p) => p.project_slug).join(' · ')}`}
                    </div>
                  </TableCell>
                  <TableCell className="p-0 p-2.5 align-[inherit] text-[13px]">
                    {t.assignee_kind === 'agent' ? 'An agent' : t.assignee}{' '}
                    <span className="text-tertiary">
                      {statusLabel(t).toLowerCase()}
                    </span>
                    {returnLabel(t.return_step) && (
                      <span className="bg-amber-bg text-amber-text ml-1.5 rounded-lg px-2 py-px font-medium">
                        → {returnLabel(t.return_step)}
                      </span>
                    )}
                    {t.progress_note && (
                      <div className="text-secondary mt-0.5 italic">
                        {t.progress_note}
                      </div>
                    )}
                  </TableCell>
                  <TableCell className="text-tertiary p-0 px-2.5 py-2.5 text-right align-[inherit] tabular-nums">
                    {
                      formatElapsed(
                        Date.now() - Date.parse(t.updated_at),
                      ).split(' ')[0]
                    }
                  </TableCell>
                  <TableCell className="p-0 py-2.5 pr-4.5 pl-2.5 align-[inherit]">
                    <HandedOffActions
                      group={group}
                      me={me}
                      orgSlug={orgSlug}
                      t={t}
                    />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </TableCard>
        </>
      )}
    </section>
  )
}

/** The Do next card of a proposal of the PM agent. */
function DecideNext({ orgSlug, p }: { orgSlug: string; p: TodoProposal }) {
  return (
    <NextCard stage="decide">
      <div className="flex flex-wrap items-start gap-x-8 gap-y-4">
        <div className="flex min-w-0 flex-1 flex-col gap-1.5">
          <div className="text-[13.5px]">
            <StageMark stage="decide" />
          </div>
          <h2 className="text-[21px] leading-snug font-medium">
            <ProposalTitle p={p} />
          </h2>
          <InitiativeMeta p={p} />
        </div>
        <WaitFigure t={p} />
      </div>
      <ProposalBody
        initiative={{ key: p.initiative }}
        orgSlug={orgSlug}
        proposal={p}
      />
    </NextCard>
  )
}

function DoNext({
  me,
  onRank,
  orgSlug,
  rank,
  t,
}: {
  me: string
  onRank: () => void
  orgSlug: string
  rank: ReactNode
  t: TicketTodoItem
}) {
  if (t.stage === 'review')
    return <ReviewNext me={me} orgSlug={orgSlug} t={t} />
  const why =
    urgentLabel(t) ||
    (isLate(t)
      ? `${Math.round(t.waited_hours / (t.target_hours ?? 1))}× past its target`
      : '')
  return (
    <NextCard stage={t.stage}>
      <div className="flex flex-wrap items-start gap-x-8 gap-y-4">
        <div className="flex min-w-0 flex-[1_1_560px] flex-col gap-1.5">
          <div className="flex flex-wrap items-center gap-2 text-[13.5px]">
            <StageMark stage={t.stage} />
            {why && <span className="text-danger font-medium">{why}</span>}
          </div>
          <h2 className="text-[21px] leading-snug font-medium">
            <TicketTitle orgSlug={orgSlug} t={t} />
          </h2>
          <SummaryChips fields={t.summary_fields} />
          <Meta orgSlug={orgSlug} t={t} />
          <div className="mt-1.5 text-[15px]">
            <WhatToDo me={me} orgSlug={orgSlug} t={t} />
          </div>
        </div>
        <div className="flex flex-col items-end gap-3">
          <WaitFigure t={t} />
          <TodoActions onRank={onRank} orgSlug={orgSlug} t={t} />
        </div>
      </div>
      {rank}
    </NextCard>
  )
}

/** The release of each environment, marked when it has the change. */
function EnvTrack({ track }: { track: TicketTodoItem['track'] }) {
  if (track.length === 0) return null
  return (
    <div className="mt-1 flex flex-wrap gap-3.5">
      {track.map((e) => {
        const on = e.has_change
        return (
          <span
            className="flex items-center gap-1.5 text-[12.5px]"
            key={e.slug}
          >
            <span
              aria-hidden="true"
              className={cn(
                'size-2.25 rounded-xs border',
                on ? 'border-success bg-success' : 'border-secondary',
              )}
            />
            <span className="text-tertiary">{e.name}</span>
            <span
              className={cn('font-mono', on ? 'font-medium' : 'text-tertiary')}
            >
              {e.tag ?? '—'}
            </span>
          </span>
        )
      })}
    </div>
  )
}

function Filters({
  counts,
  onPick,
  value,
}: {
  counts: Record<'all' | Stage, number>
  onPick: (s: 'all' | Stage) => void
  value: 'all' | Stage
}) {
  // Verify and Merge show only when a row has them.
  const items: ('all' | Stage)[] = [
    'all',
    ...STAGE_ORDER.filter(
      (s) => counts[s] > 0 || (s !== 'verify' && s !== 'merge'),
    ),
  ]
  return (
    <SegmentedControl
      ariaLabel="Filter by action"
      onValueChange={(v) => onPick(v as 'all' | Stage)}
      value={value}
    >
      {items.map((s) => (
        <SegmentedControlItem key={s} value={s}>
          {s === 'all' ? 'All' : STAGES[s].label} {counts[s]}
        </SegmentedControlItem>
      ))}
    </SegmentedControl>
  )
}

function InitiativeMeta({ p }: { p: TodoProposal }) {
  return (
    <div className="text-tertiary text-xs">
      <span className="font-mono">{p.initiative}</span> · {p.initiative_name}
    </div>
  )
}

function Meta({ orgSlug, t }: { orgSlug: string; t: TicketTodoItem }) {
  const projects = projectsLabel(t)
  return (
    <div className="text-tertiary text-xs">
      <Link
        className="font-mono hover:underline"
        to={ticketsPath(orgSlug, t.short_id)}
      >
        {t.short_id}
      </Link>
      {projects && ` · ${projects}`}
    </div>
  )
}

/** The shell of a Do next card. */
function NextCard({ children, stage }: { children: ReactNode; stage: Stage }) {
  return (
    <section
      aria-label="Do next"
      className="border-border bg-card flex flex-col gap-4 rounded-lg border border-t-[3px] px-5.5 py-5"
      style={{ borderTopColor: STAGES[stage].color }}
    >
      {children}
    </section>
  )
}

/** The project of a ticket, or how many it has; null with none. */
function projectsLabel(t: TicketTodoItem): null | string {
  if (t.projects.length > 1) return `${t.projects.length} projects`
  return t.projects[0]?.slug ?? null
}

function ProposalTitle({ p }: { p: TodoProposal }) {
  return (
    <Link
      className="font-medium hover:underline"
      to={initiativePath(p.initiative, 'decisions', p.id)}
    >
      {p.summary}
    </Link>
  )
}

function PullRequestLink({
  pr,
}: {
  pr: TicketTodoItem['pull_requests'][number]
}) {
  return (
    <a
      className="text-info font-mono hover:underline"
      href={pr.url}
      rel="noreferrer"
      target="_blank"
    >
      {pr.url.split('/')[4] ?? 'PR'}#{pr.number}
    </a>
  )
}

/** The Do next card of a ticket to review: the wait shows one time. */
function ReviewNext({
  me,
  orgSlug,
  t,
}: {
  me: string
  orgSlug: string
  t: TicketTodoItem
}) {
  const { displayNames } = useUserDisplayNames()
  const pr = shownPullRequest(t)
  const projects = projectsLabel(t)
  const note = t.handoff?.note?.trim()
  const from = handoffLine(t, me, displayNames)
  const alerts = [isLate(t) ? 'Past target' : '', urgentLabel(t)].filter(
    Boolean,
  )
  const dot = <span className="text-tertiary">·</span>
  return (
    <section
      aria-label="Do next"
      className="border-tertiary bg-primary flex flex-col rounded-lg border border-t-[3px] px-5.5 pt-5.25 pb-5.75"
      style={{ borderTopColor: STAGES.review.color }}
    >
      <p className="text-sm leading-5 font-medium">
        Waiting {formatWaitLong(t.waited_hours)}
        {alerts.map((alert) => (
          <span className="text-danger" key={alert}>
            {' '}
            <span className="mx-1">·</span> {alert}
          </span>
        ))}
      </p>
      <h2 className="mt-1.75 text-[21px] leading-6.25 font-medium wrap-anywhere">
        <TicketTitle orgSlug={orgSlug} t={t} />
      </h2>
      <p className="text-secondary mt-2.25 font-mono text-xs leading-5 wrap-anywhere">
        <Link className="hover:underline" to={ticketsPath(orgSlug, t.short_id)}>
          {t.short_id}
        </Link>
        {pr && (
          <>
            {' '}
            {dot} <PullRequestLink pr={pr} />
            {(pr.state === 'merged' || pr.state === 'closed') && ` ${pr.state}`}
          </>
        )}
        {projects && (
          <>
            {' '}
            {dot} {projects}
          </>
        )}
      </p>
      <SummaryChips className="mt-2" fields={t.summary_fields} />
      {note && (
        <p
          className="text-secondary mt-2 line-clamp-3 text-sm whitespace-pre-line"
          title={note}
        >
          {note}
        </p>
      )}
      {from && <p className="text-secondary mt-1 text-xs">{from}</p>}
      <EnvTrack track={t.track} />
      <div className="mt-6.25 flex flex-wrap items-center justify-between gap-x-4 gap-y-3">
        <TodoActions layout="card" onRank={() => {}} orgSlug={orgSlug} t={t} />
        {t.assignee?.toLowerCase() === me && (
          <ProgressNote
            buttonClassName="text-secondary whitespace-nowrap"
            orgSlug={orgSlug}
            task={t}
          />
        )}
      </div>
    </section>
  )
}

/** The pull request of a row: the first unshipped one, else the first. */
function shownPullRequest(t: TicketTodoItem) {
  return t.pull_requests.find((p) => p.unshipped) ?? t.pull_requests[0]
}

function StageMark({ stage }: { stage: Stage }) {
  return (
    <span className="inline-flex items-center gap-1.5 font-medium">
      <span
        aria-hidden="true"
        className="size-2 rounded-full"
        style={{ background: STAGES[stage].color }}
      />
      {STAGES[stage].label}
    </span>
  )
}

function TableCard({
  children,
  count,
  note,
  title,
}: {
  children: ReactNode
  count: number
  note: string
  title: string
}) {
  return (
    <section
      aria-label={title}
      className="border-border bg-card overflow-hidden rounded-lg border"
    >
      <div className="flex flex-wrap items-center gap-2 px-4.5 pt-3.5 pb-3">
        <h2 className="text-base font-medium">{title}</h2>
        <span className="bg-secondary text-secondary rounded-full px-2 text-[12.5px] font-medium">
          {count}
        </span>
        <span className="text-tertiary ml-1.5 text-[13px]">{note}</span>
      </div>
      <div className="overflow-x-auto">
        <Table className="w-full min-w-225 border-collapse text-[13.5px]">
          {children}
        </Table>
      </div>
    </section>
  )
}

/** A row of the Then table, with what opens below it. */
function ThenRow({
  actions,
  panel,
  position,
  row,
  title,
  what,
}: {
  actions: ReactNode
  panel: ReactNode
  position: number
  row: TodoRow
  title: ReactNode
  what: ReactNode
}) {
  return (
    <>
      <TableRow className="border-border border-t border-b-0 align-top first:border-t-0">
        <TableCell className="text-tertiary p-0 py-2.5 pr-2.5 pl-4.5 text-right align-[inherit] tabular-nums">
          {position}
        </TableCell>
        <TableCell className="p-0 p-2.5 align-[inherit]">
          <Waited t={row} />
        </TableCell>
        <TableCell className="p-0 p-2.5 align-[inherit]">
          <StageMark stage={row.stage} />
        </TableCell>
        <TableCell className="p-0 p-2.5 align-[inherit]">{title}</TableCell>
        <TableCell className="p-0 p-2.5 align-[inherit]">{what}</TableCell>
        <TableCell className="p-0 py-2.5 pr-4.5 pl-2.5 align-[inherit]">
          {actions}
        </TableCell>
      </TableRow>
      {panel && (
        <TableRow className="bg-amber-bg/40 hover:bg-amber-bg/40 border-b-0">
          <TableCell className="p-0 px-4 pb-5 align-[inherit]" colSpan={6}>
            {panel}
          </TableCell>
        </TableRow>
      )}
    </>
  )
}

/** A ticket's title, linked to the ticket like its short id. */
function TicketTitle({
  orgSlug,
  t,
}: {
  orgSlug: string
  t: { short_id: string; title: string }
}) {
  return (
    <Link
      className="font-medium hover:underline"
      to={ticketsPath(orgSlug, t.short_id)}
    >
      {t.title}
    </Link>
  )
}

function Waited({ t }: { t: TodoRow }) {
  const hot = isLate(t) || isUrgent(t)
  return (
    <>
      <div className="flex items-center gap-2">
        <span
          className={cn(
            'w-8 text-right font-medium tabular-nums',
            hot && 'text-danger',
          )}
        >
          {formatWait(t.waited_hours)}
        </span>
        <span
          aria-hidden="true"
          className="h-0.75"
          style={{
            background: hot
              ? 'var(--ds-text-danger)'
              : 'var(--ds-text-tertiary)',
            width: logWidth(t.waited_hours),
          }}
        />
      </div>
      <div
        className={cn(
          'text-[11.5px] tabular-nums',
          hot ? 'text-danger' : 'text-tertiary',
        )}
      >
        {overLabel(t)}
      </div>
    </>
  )
}

/** The large wait of a Do next card. */
function WaitFigure({ t }: { t: TodoRow }) {
  return (
    <div className="text-right">
      <div
        className={cn(
          'text-[28px] leading-tight font-medium tabular-nums',
          (isLate(t) || isUrgent(t)) && 'text-danger',
        )}
      >
        {formatWait(t.waited_hours)}
      </div>
      <div className="text-tertiary text-xs">{overLabel(t)}</div>
    </div>
  )
}

/**
 * The sentence (the hand-off note when there is one) and who handed it
 * over, the PR line and the env track of a row.
 */
function WhatToDo({
  me,
  orgSlug,
  t,
}: {
  me: string
  orgSlug: string
  t: TicketTodoItem
}) {
  const { displayNames } = useUserDisplayNames()
  const pr = shownPullRequest(t)
  const note = t.handoff?.note?.trim()
  const from = handoffLine(t, me, displayNames)
  return (
    <>
      <div
        className={cn(
          'text-secondary',
          note && 'line-clamp-3 whitespace-pre-line',
        )}
        title={note || undefined}
      >
        {todoLine(t)}
      </div>
      {from && <div className="text-tertiary mt-0.5 text-xs">{from}</div>}
      {t.assignee?.toLowerCase() === me && (
        <div className="mt-0.5">
          <ProgressNote orgSlug={orgSlug} task={t} />
        </div>
      )}
      {pr && (
        <div className="mt-0.5 text-[12.5px]">
          <PullRequestLink pr={pr} />{' '}
          <span className="text-tertiary">
            {pr.state === 'open' && pr.created_at
              ? `open ${Math.round((Date.now() - Date.parse(pr.created_at)) / DAY_MS)} days`
              : pr.state}
          </span>
        </div>
      )}
      <EnvTrack track={t.track} />
    </>
  )
}

/** The first ticket that the user can start, when nothing is late. */
function WorkNextLine({
  orgSlug,
  t,
}: {
  orgSlug: string
  t: NonNullable<WorkNext['ticket']>
}) {
  return (
    <section
      aria-label="Work next"
      className="border-border bg-card flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border px-5.5 py-3"
    >
      <p className="text-overline text-tertiary uppercase">Work next</p>
      <p className="min-w-0 flex-1 text-[13.5px]">
        <Link
          className="text-primary font-medium hover:underline"
          to={ticketsPath(orgSlug, t.short_id)}
        >
          {t.short_id} {t.title}
        </Link>
        <span className="text-tertiary">
          {t.initiative && ` · ${t.initiative.name} (${t.initiative.level})`}
          {t.assignee ? ' · yours' : ' · unassigned'}
        </span>
      </p>
      <WorkNextAction orgSlug={orgSlug} t={t} />
    </section>
  )
}
