import { useCallback, useEffect, useMemo, useRef } from 'react'

import { useLocation, useNavigate, useNavigationType } from 'react-router-dom'

import { session, storage } from '@/lib/storage'
import type { TicketStatus } from '@/types'

/**
 * "Me": as an assignee, the API's `mine`; as an owner, the email of the
 * user.
 */
export const ME = 'me'

export const TASK_STATES: { label: string; value: TicketStatus }[] = [
  { label: 'Needs input', value: 'blocked' },
  { label: 'Running', value: 'running' },
  { label: 'Paused', value: 'paused' },
  { label: 'Queued', value: 'queued' },
  { label: 'Closed', value: 'closed' },
]

/** The schema params of any ticket: only its `filterable` is read. */
export const ANY_TICKET = { label: [], priority: 'normal', type: 'task' }

/** Every status of a ticket that is not closed. */
export const OPEN_STATUSES: TicketStatus[] = [
  'held',
  'queued',
  'running',
  'paused',
  'open',
  'in_progress',
  'needs_review',
  'blocked',
]

/** A custom field that the list can filter on, and its values. */
export interface FilterField {
  label: string
  name: string
  values: string[]
}

export interface TaskFilters {
  agents: string[]
  assignees: string[]
  /** One row for each workflow run. Not counted as a filter. */
  byRun: boolean
  /** Custom fields: tickets with one of the values of each field. */
  fields: Record<string, string[]>
  /** Tickets of one of these initiatives, by key. */
  initiatives: string[]
  /** Tickets with every one of these labels. */
  labels: string[]
  owners: string[]
  /** Tickets associated with one of these projects, by id. */
  projects: string[]
  /** The search text. Not counted as a filter. */
  q: string
  states: TicketStatus[]
  /** Also list the tickets of swarm runs (ADR 0029). */
  swarmRuns: boolean
  teams: string[]
}

export const NO_FILTERS: TaskFilters = {
  agents: [],
  assignees: [],
  byRun: false,
  fields: {},
  initiatives: [],
  labels: [],
  owners: [],
  projects: [],
  q: '',
  states: [],
  swarmRuns: false,
  teams: [],
}

export function activeCount(filters: TaskFilters): number {
  return (
    [
      filters.agents,
      filters.assignees,
      filters.initiatives,
      filters.labels,
      filters.owners,
      filters.projects,
      filters.states,
      filters.teams,
      ...Object.values(filters.fields),
    ].filter((values) => values.length > 0).length + Number(filters.swarmRuns)
  )
}

/**
 * The custom field filters as the API takes them: `field:in:a,b`. The API
 * splits `in` on commas, so one value with a comma goes as `eq`. The filter
 * control selects such a value alone ({@link toggleFieldValue}); a value
 * with a comma among others, only possible from an edited address, is not
 * sent.
 */
export function fieldFilters(filters: TaskFilters): string[] {
  return Object.entries(filters.fields).flatMap(([name, values]) => {
    if (values.length === 1 && values[0].includes(','))
      return [`${name}:eq:${values[0]}`]
    const plain = values.filter((v) => !v.includes(','))
    return plain.length > 0 ? [`${name}:in:${plain.join(',')}`] : []
  })
}

export function readFilters(search: string): TaskFilters {
  const params = new URLSearchParams(search)
  const states = new Set(params.getAll('state'))
  const fields: Record<string, string[]> = {}
  for (const filter of params.getAll('filter')) {
    const [name, op, ...rest] = filter.split(':')
    const value = rest.join(':')
    if (name && op === 'eq') fields[name] = [value]
    else if (name && op === 'in') fields[name] = unique(value.split(','))
  }
  return {
    agents: unique(params.getAll('agent')),
    assignees: unique(params.getAll('assignee')),
    byRun: params.get('group') === 'run',
    fields,
    initiatives: unique(params.getAll('initiative')),
    labels: unique(params.getAll('label')),
    owners: unique(params.getAll('owner')),
    projects: unique(params.getAll('project')),
    q: params.get('q') ?? '',
    states: TASK_STATES.map((s) => s.value).filter((s) => states.has(s)),
    swarmRuns: params.get('swarm_runs') === '1',
    teams: unique(params.getAll('team')),
  }
}

/**
 * The values of a custom field filter after a toggle of one value. The API
 * splits `in` on commas, so a value with a comma is selected alone (see
 * {@link fieldFilters}).
 */
export function toggleFieldValue(values: string[], value: string): string[] {
  if (values.includes(value)) return values.filter((v) => v !== value)
  if (value.includes(',') || values.some((v) => v.includes(','))) return [value]
  return [...values, value]
}

const KEYS = [
  'agent',
  'assignee',
  'filter',
  'group',
  'initiative',
  'label',
  'owner',
  'project',
  'q',
  'state',
  'swarm_runs',
  'team',
]

const STORED_FILTERS = 'imbi.tickets.filters'

/** The last choice of the user, for a new browser tab. */
const STORED_BY_RUN = 'imbi.tasks.byRun'

const defaultFilters = () =>
  `?assignee=${ME}` +
  (storage.getItem(STORED_BY_RUN) === 'true' ? '&group=run' : '')

/**
 * The inbox filters, which live in the address, so a link, Back, and
 * Forward all change them. A link, a tab in the task pane, or a page
 * load goes to a path with no filter query; that keeps the last filters
 * (in session storage, so a link from another page or a reload keeps
 * them too) and puts them back in the address. The first visit in a
 * browser tab starts with the user's own tickets; cleared filters stay
 * cleared. Back or Forward to such a path clears them. A page load is
 * also a POP, but its location key is `default`.
 *
 * The inbox of one project (`inProject`) has no Project filter: its
 * address carries none, and the stored one, which the filters returned
 * carry, stays as the Tickets page set it.
 */
export function useTaskFilters(inProject = false) {
  const { hash, key, pathname, search, state } = useLocation()
  const navigate = useNavigate()
  const navigation = useNavigationType()
  // ponytail: Back to the first entry of the page load also has key
  // `default`, so it keeps the last filters instead of clearing them.
  const inAddress =
    hasFilters(search) || (navigation === 'POP' && key !== 'default')
  // Session storage can be blocked or full. Without this, the default
  // would come back when the user removes the last filter.
  const last = useRef<string>(undefined)
  const stored =
    last.current ?? session.getItem(STORED_FILTERS) ?? defaultFilters()
  const filters = useMemo(() => {
    const read = readFilters(inAddress ? search : stored)
    return inProject
      ? { ...read, projects: readFilters(stored).projects }
      : read
  }, [inAddress, inProject, search, stored])
  const remember = useCallback((next: TaskFilters) => {
    last.current = writeFilters('', next)
    session.setItem(STORED_FILTERS, last.current)
  }, [])
  useEffect(() => remember(filters), [filters, remember])
  const shown = useCallback(
    (next: TaskFilters) => (inProject ? { ...next, projects: [] } : next),
    [inProject],
  )
  const go = useCallback(
    (next: TaskFilters) =>
      navigate(
        { hash, pathname, search: writeFilters(search, shown(next)) },
        { replace: true, state },
      ),
    [hash, navigate, pathname, search, shown, state],
  )
  useEffect(() => {
    // A Project parameter in a project inbox address is ignored, so it
    // comes out, or ticket links would carry it.
    const ignored = inProject && new URLSearchParams(search).has('project')
    if (ignored || (!inAddress && writeFilters('', shown(filters)))) go(filters)
  }, [filters, go, inAddress, inProject, search, shown])
  const setFilters = useCallback(
    (next: TaskFilters) => {
      if (next.byRun !== filters.byRun)
        storage.setItem(STORED_BY_RUN, JSON.stringify(next.byRun))
      remember(next)
      go(next)
    },
    [filters.byRun, go, remember],
  )
  return [filters, setFilters] as const
}

export function writeFilters(search: string, filters: TaskFilters): string {
  const params = new URLSearchParams(search)
  for (const key of KEYS) params.delete(key)
  for (const state of filters.states) params.append('state', state)
  for (const agent of filters.agents) params.append('agent', agent)
  for (const assignee of filters.assignees) params.append('assignee', assignee)
  for (const key of filters.initiatives) params.append('initiative', key)
  for (const label of filters.labels) params.append('label', label)
  for (const owner of filters.owners) params.append('owner', owner)
  for (const team of filters.teams) params.append('team', team)
  for (const project of filters.projects) params.append('project', project)
  for (const filter of fieldFilters(filters)) params.append('filter', filter)
  if (filters.swarmRuns) params.set('swarm_runs', '1')
  if (filters.q) params.set('q', filters.q)
  if (filters.byRun) params.set('group', 'run')
  const text = params.toString()
  return text ? `?${text}` : ''
}

function hasFilters(search: string): boolean {
  const params = new URLSearchParams(search)
  return KEYS.some((key) => params.has(key))
}

function unique(values: string[]): string[] {
  return [...new Set(values.filter(Boolean))]
}
