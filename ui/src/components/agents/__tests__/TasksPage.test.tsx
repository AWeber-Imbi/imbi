import { Link, Route, Routes } from 'react-router-dom'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { ProjectTicketsTab } from '@/components/project/ProjectTicketsTab'
import { LegacyTasksRedirect } from '@/pages/LegacyTasksRedirect'
import { act, fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { TicketListItem } from '@/types'

import { AgentsArea } from '../AgentsArea'
import { groupOf } from '../taskEvents'
import { EVENT_POLL_MS } from '../taskQueries'
import { TasksPage } from '../TasksPage'
import { agent, catalog, promptVersion } from './fixtures'
import { event, task, unitItem, unitRow } from './taskFixtures'
import { fireScroll, layout, scrollPane } from './virtualLayout'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  controlTicket: vi.fn(),
  countTickets: vi.fn(),
  countWaitingTickets: vi.fn(),
  createTicket: vi.fn(),
  deleteTicket: vi.fn(),
  getAgentToolCatalog: vi.fn(),
  getProjectListItem: vi.fn(),
  getProjectsSlim: vi.fn(),
  getTicket: vi.fn(),
  getTicketPosition: vi.fn(),
  getTicketSchema: vi.fn(() => Promise.resolve({ sections: [] })),
  listAdminUsers: vi.fn(),
  listAgents: vi.fn(),
  listInitiatives: vi.fn(() => Promise.resolve([])),
  listTeams: vi.fn(() => Promise.resolve([])),
  listTicketEvents: vi.fn(),
  listTickets: vi.fn(),
  reassignTicket: vi.fn(),
  replyTicket: vi.fn(),
  resolvePrompt: vi.fn(),
  resolveTicketRequest: vi.fn(),
  retryTicket: vi.fn(),
  updateTicket: vi.fn(),
}))

const ORGS = vi.hoisted(() => [{ slug: 'acme' }, { slug: 'beta' }])
const setSelectedOrganization = vi.hoisted(() => vi.fn())

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({
    organizations: ORGS,
    selectedOrganization: ORGS[0],
    setSelectedOrganization,
  }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      is_admin: true,
      organizations: [
        { organization_slug: 'acme', permissions: [] },
        { organization_slug: 'beta', permissions: [] },
      ],
      permissions: [],
    },
  }),
}))

const BLOCKED = task({
  blocked_since: '2026-10-08T12:00:03Z',
  last_seq: 3,
  short_id: 'T-3',
  status: 'blocked',
  title: 'Apply the fix',
})

const LOG = [
  event(
    1,
    'task.created',
    {},
    { actor_id: 'dev@example.com', actor_kind: 'human', channel: 'web' },
  ),
  event(2, 'turn', { body: 'I read the task.' }),
  event(3, 'request.opened', {
    kind: 'feedback',
    options: ['yes', 'no'],
    request_id: 'req-1',
    title: 'Apply the fix?',
    why: 'One question.',
  }),
]

const TASKS = [
  task({
    closed_at: '2026-10-08T11:00:00Z',
    outcome: 'done_acted',
    short_id: 'T-1',
    status: 'closed',
    title: 'Old work',
  }),
  task({ short_id: 'T-4', status: 'running', title: 'Busy' }),
  BLOCKED,
  task({
    blocked_since: '2026-10-08T09:00:00Z',
    owner: 'pat@example.com',
    short_id: 'T-2',
    status: 'paused',
    title: 'Waiting longest',
  }),
]

type Position = Awaited<ReturnType<typeof endpoints.getTicketPosition>>

function closedTask(n: number) {
  return task({
    closed_at: `2026-10-0${n}T11:00:00Z`,
    id: `closed-${n}`,
    outcome: 'done_acted',
    short_id: `T-${10 + n}`,
    status: 'closed',
    title: `Closed ${n}`,
  })
}

/** The titles of the tasks in the inbox, in order. */
function inboxTitles() {
  return screen
    .getAllByRole('link')
    .filter((a) => a.getAttribute('href')?.startsWith('/tickets/acme/'))
    .map((a) => {
      // The title, less the workflow name that a unit row adds after it.
      const el = a.querySelector('.text-sm.font-medium')
      const extra = el?.querySelector('.ml-2')?.textContent ?? ''
      return el?.textContent?.slice(0, el.textContent.length - extra.length)
    })
}

function renderAt(path: string) {
  window.history.pushState({}, '', path)
  return render(
    <Routes>
      <Route element={<TasksPage />} path="/tickets/:slug?/:action?/:tab?" />
      <Route
        element={<LegacyTasksRedirect />}
        path="/agents/tasks/:slug?/:action?/:tab?"
      />
      <Route
        element={<AgentsArea />}
        path="/agents/:section?/:slug?/:action?/:tab?"
      />
    </Routes>,
  )
}

/** Serves `tasks` as the API does: counted and paged by inbox group. */
function serve(tasks: TicketListItem[]) {
  const matching = (params: endpoints.TicketListParams) =>
    tasks.filter(
      (t) =>
        !params.status ||
        params.status.includes(t.status) ||
        (params.status.includes('blocked') && groupOf(t) === 'input'),
    )
  vi.mocked(endpoints.countTickets).mockImplementation(async (_org, params) => {
    const counts = { closed: 0, input: 0, paused: 0, queued: 0, running: 0 }
    for (const t of matching(params)) counts[groupOf(t)] += 1
    return counts
  })
  vi.mocked(endpoints.listTickets).mockImplementation(async (_org, params) => {
    const found = matching(params)
    if (!params.group) return found
    const time = (value: null | string | undefined) =>
      value ? Date.parse(value) : 0
    const group = found.filter((t) => groupOf(t) === params.group)
    // The API sorts waiting tasks oldest block first, closed newest first.
    if (params.group === 'input')
      group.sort((a, b) => time(a.blocked_since) - time(b.blocked_since))
    if (params.group === 'closed')
      group.sort((a, b) => time(b.closed_at) - time(a.closed_at))
    const offset = params.offset ?? 0
    return group.slice(offset, offset + (params.limit ?? 50))
  })
}

describe('Tasks', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.sessionStorage.clear()
    // Cleared filters: without them, the page shows only my tickets.
    window.sessionStorage.setItem('imbi.tickets.filters', '')
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        disconnect() {}
        observe() {}
      },
    )
    vi.mocked(endpoints.listAgents).mockResolvedValue([agent()])
    vi.mocked(endpoints.listAdminUsers).mockResolvedValue([])
    vi.mocked(endpoints.countWaitingTickets).mockResolvedValue({ count: 2 })
    serve(TASKS)
    vi.mocked(endpoints.getTicket).mockResolvedValue(BLOCKED)
    vi.mocked(endpoints.listTicketEvents).mockImplementation(
      async (_org, _id, afterSeq) => LOG.filter((e) => e.seq > afterSeq),
    )
  })

  it('groups the inbox, oldest block first, with the waiting count', async () => {
    renderAt('/tickets')
    await screen.findByText('Waiting longest')
    await waitFor(() =>
      expect(inboxTitles()).toEqual([
        'Waiting longest',
        'Apply the fix',
        'Busy',
        'Old work',
      ]),
    )
    expect(
      screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent),
    ).toEqual(['Human input required2', 'Running1', 'Recently closed1'])
    expect(screen.getByText('4 tickets')).toBeInTheDocument()
  })

  it('links each task with its org', async () => {
    renderAt('/tickets')
    expect((await screen.findByText('Busy')).closest('a')).toHaveAttribute(
      'href',
      '/tickets/acme/T-4',
    )
  })

  it('lists the tickets of a project in its Tickets tab', async () => {
    window.history.pushState({}, '', '/projects/widget/p-1/tickets')
    render(
      <ProjectTicketsTab
        basePath="/projects/widget/p-1/tickets"
        orgSlug="acme"
        projectId="p-1"
      />,
    )
    expect((await screen.findByText('Busy')).closest('a')).toHaveAttribute(
      'href',
      '/projects/widget/p-1/tickets/T-4',
    )
    expect(endpoints.countTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ project_id: ['p-1'] }),
      expect.anything(),
    )
    expect(endpoints.listTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ project_id: ['p-1'] }),
      expect.anything(),
    )
  })

  it('filters the inbox by project', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      { archived: false, id: 'p-9', slug: 'widget' },
    ] as never)
    renderAt('/tickets?project=p-9')
    await screen.findByText('Busy')
    expect(endpoints.countTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ project_id: ['p-9'] }),
      expect.anything(),
    )
    expect(await screen.findByText('Project is')).toBeInTheDocument()
    expect(screen.getByText('widget')).toBeInTheDocument()
    // A new list query does not read the projects again.
    fireEvent.click(screen.getByRole('button', { name: 'Show swarm runs' }))
    await waitFor(() =>
      expect(endpoints.countTickets).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ swarm_runs: true }),
        expect.anything(),
      ),
    )
    expect(endpoints.getProjectsSlim).toHaveBeenCalledTimes(1)
  })

  it('offers a selected archived project in the Project menu', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      { archived: false, id: 'p-9', slug: 'widget' },
    ] as never)
    vi.mocked(endpoints.getProjectListItem).mockResolvedValue({
      archived: true,
      id: 'p-8',
      slug: 'legacy',
    } as never)
    renderAt('/tickets?project=p-8')
    await screen.findByText('Busy')
    expect(await screen.findByText('legacy')).toBeInTheDocument()
    expect(endpoints.getProjectListItem).toHaveBeenCalledWith(
      'acme',
      'p-8',
      expect.anything(),
    )
    expect(endpoints.getProjectListItem).toHaveBeenCalledTimes(1)
  })

  it('leaves the Project filter out of a project Tickets tab', async () => {
    window.history.pushState({}, '', '/projects/widget/p-1/tickets?project=p-9')
    render(
      <ProjectTicketsTab
        basePath="/projects/widget/p-1/tickets"
        orgSlug="acme"
        projectId="p-1"
      />,
    )
    await screen.findByText('Busy')
    expect(endpoints.countTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ project_id: ['p-1'] }),
      expect.anything(),
    )
    expect(endpoints.countTickets).not.toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ project_id: ['p-9'] }),
      expect.anything(),
    )
    expect(screen.queryByText('Project is')).not.toBeInTheDocument()
    expect(endpoints.getProjectsSlim).not.toHaveBeenCalled()
    // No count for a filter the tab does not show.
    expect(screen.getByRole('button', { name: 'Filter' })).toHaveTextContent(
      /^Filter$/,
    )
  })

  it('keeps the Project filter of the Tickets page in a project tab', async () => {
    window.sessionStorage.setItem('imbi.tickets.filters', '?project=p-2')
    window.history.pushState(
      {},
      '',
      '/projects/widget/p-1/tickets?state=running',
    )
    render(
      <ProjectTicketsTab
        basePath="/projects/widget/p-1/tickets"
        orgSlug="acme"
        projectId="p-1"
      />,
    )
    await screen.findByText('Busy')
    expect(endpoints.countTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ project_id: ['p-1'], status: ['running'] }),
      expect.anything(),
    )
    expect(window.sessionStorage.getItem('imbi.tickets.filters')).toBe(
      '?state=running&project=p-2',
    )
    expect(window.location.search).toBe('?state=running')
  })

  it('drops a Project parameter from a project tab address', async () => {
    window.sessionStorage.setItem('imbi.tickets.filters', '?project=p-2')
    window.history.pushState(
      {},
      '',
      '/projects/widget/p-1/tickets?project=p-9&state=running',
    )
    render(
      <ProjectTicketsTab
        basePath="/projects/widget/p-1/tickets"
        orgSlug="acme"
        projectId="p-1"
      />,
    )
    await screen.findByText('Busy')
    await waitFor(() => expect(window.location.search).toBe('?state=running'))
    expect(window.sessionStorage.getItem('imbi.tickets.filters')).toBe(
      '?state=running&project=p-2',
    )
  })

  it('offers the initiative action in a project tab without filters', async () => {
    vi.mocked(endpoints.listInitiatives).mockResolvedValue([
      { key: 'I-1', name: 'Launch' },
    ] as never)
    window.history.pushState({}, '', '/projects/widget/p-1/tickets')
    render(
      <ProjectTicketsTab
        basePath="/projects/widget/p-1/tickets"
        orgSlug="acme"
        projectId="p-1"
      />,
    )
    await screen.findByText('Busy')
    expect(
      await screen.findByRole('button', {
        name: 'Add these tickets to an initiative',
      }),
    ).toBeInTheDocument()
  })

  it('shows the summary fields of a row as chips', async () => {
    serve([
      task({
        short_id: 'T-4',
        status: 'running',
        summary_fields: [
          {
            key: 'stage',
            title: 'Stage',
            value: 'review',
            'x-ui': { 'color-map': { review: 'amber' }, summary: true },
          },
        ],
        title: 'Busy',
      }),
      task({ short_id: 'T-5', status: 'running', title: 'Plain' }),
    ])
    renderAt('/tickets')
    const busy = (await screen.findByText('Busy')).closest('a')!
    const chip = within(busy).getByTitle('Stage: review')
    expect(chip).toHaveTextContent('Stage: review')
    expect(chip).toHaveClass('bg-warning')
    const plain = screen.getByText('Plain').closest('a')!
    expect(within(plain).queryByText('Stage:')).not.toBeInTheDocument()
  })

  it('redirects an old Agents > Tasks link to the ticket', async () => {
    renderAt('/agents/tasks/acme/T-3/trajectory#e6')
    await waitFor(() =>
      expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
    )
    expect(window.location.hash).toBe('#e6')
  })

  it('keeps the inbox filter when it redirects an old link', async () => {
    renderAt('/agents/tasks/acme/T-3?state=blocked#e6')
    await waitFor(() =>
      expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
    )
    expect(window.location.search).toBe('?state=blocked')
    expect(window.location.hash).toBe('#e6')
  })

  it('redirects an old Agents > Tasks link without an org', async () => {
    renderAt('/agents/tasks/T-3/trajectory?state=blocked#e6')
    await waitFor(() =>
      expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
    )
    expect(window.location.search).toBe('?state=blocked')
    expect(window.location.hash).toBe('#e6')
  })

  it('redirects the old Agents > Tasks list', async () => {
    renderAt('/agents/tasks')
    await waitFor(() => expect(window.location.pathname).toBe('/tickets'))
  })

  it('redirects an old link to the selected org', async () => {
    renderAt('/tickets/T-3/input')
    await waitFor(() =>
      expect(window.location.pathname).toBe('/tickets/acme/T-3/input'),
    )
    expect(await screen.findByRole('radio', { name: 'yes' })).toBeVisible()
  })

  it('opens a task in the org of the link', async () => {
    renderAt('/tickets/beta/T-3')
    await waitFor(() =>
      expect(endpoints.getTicket).toHaveBeenCalledWith(
        'beta',
        'T-3',
        expect.anything(),
      ),
    )
    expect(setSelectedOrganization).toHaveBeenCalledWith(ORGS[1])
    expect(endpoints.getTicket).not.toHaveBeenCalledWith(
      'acme',
      'T-3',
      expect.anything(),
    )
  })

  it('opens a task on the tab used last', async () => {
    vi.mocked(window.localStorage.getItem).mockImplementation((key) =>
      key === 'imbi.task.tab' ? '"statistics"' : null,
    )
    try {
      renderAt('/tickets/acme/T-3')
      expect(
        await screen.findByRole('tab', { name: /^Activity/, selected: true }),
      ).toBeInTheDocument()
      expect(screen.getByRole('radio', { name: 'Statistics' })).toHaveAttribute(
        'aria-checked',
        'true',
      )
    } finally {
      vi.mocked(window.localStorage.getItem).mockReturnValue(null)
    }
  })

  it('names the remembered tab in the address', async () => {
    vi.mocked(window.localStorage.getItem).mockImplementation((key) =>
      key === 'imbi.task.tab' ? '"trajectory"' : null,
    )
    try {
      renderAt('/tickets/acme/T-3')
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
      )
    } finally {
      vi.mocked(window.localStorage.getItem).mockReturnValue(null)
    }
  })

  it('sends an event link with no tab to the Trajectory', async () => {
    renderAt('/tickets/acme/T-3#e6')
    await waitFor(() =>
      expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
    )
    expect(window.location.hash).toBe('#e6')
  })

  it('remembers the view an old Actions link opens', async () => {
    renderAt('/tickets/acme/T-3/actions')
    await screen.findByRole('tab', { name: /^Activity/, selected: true })
    expect(window.localStorage.setItem).toHaveBeenCalledWith(
      'imbi.task.tab',
      '"conversation"',
    )
    expect(window.localStorage.setItem).toHaveBeenCalledWith(
      'imbi.task.view',
      '"conversation"',
    )
  })

  it('remembers the tab a task was opened on', async () => {
    renderAt('/tickets/acme/T-3/trajectory')
    await screen.findByRole('tab', { name: /^Activity/, selected: true })
    expect(window.localStorage.setItem).toHaveBeenCalledWith(
      'imbi.task.tab',
      '"trajectory"',
    )
  })

  it('does not open a task in an org that is not yours', async () => {
    renderAt('/tickets/zeta/T-3')
    expect(
      await screen.findByText('You are not a member of the organization zeta.'),
    ).toBeInTheDocument()
    expect(endpoints.getTicket).not.toHaveBeenCalled()
  })

  it('sizes each group by its count and reads the pages it shows', async () => {
    const closed = Array.from({ length: 60 }, (_, i) =>
      task({
        closed_at: new Date(Date.UTC(2026, 9, 1, 0, i)).toISOString(),
        id: `closed-${i}`,
        outcome: 'done_acted',
        short_id: `T-${100 + i}`,
        status: 'closed',
        title: `Closed ${i}`,
      }),
    )
    serve([...TASKS.slice(1), ...closed])
    renderAt('/tickets')
    expect(
      await screen.findByRole('heading', { name: /Recently closed60/ }),
    ).toBeInTheDocument()
    expect(await screen.findByText('Closed 0')).toBeInTheDocument()
    expect(endpoints.listTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ group: 'closed', limit: 50, offset: 50 }),
      expect.anything(),
    )
    expect(screen.getByText('63 tickets')).toBeInTheDocument()
  })

  it('reads a page only once it scrolls into view', async () => {
    const closed = Array.from({ length: 60 }, (_, i) =>
      task({
        closed_at: new Date(Date.UTC(2026, 9, 1, 0, i)).toISOString(),
        id: `closed-${i}`,
        outcome: 'done_acted',
        short_id: `T-${100 + i}`,
        status: 'closed',
        title: `Closed ${i}`,
      }),
    )
    serve([...TASKS.slice(1), ...closed])
    const isPane = (el: HTMLElement) =>
      el.classList.contains('overflow-y-auto') &&
      el.querySelector(':scope > .relative') !== null
    const spy = layout({
      content: (el) =>
        parseFloat(
          el.querySelector<HTMLElement>(':scope > .relative')?.style.height ??
            '0',
        ),
      isPane,
      pane: 600,
      row: (el) => (el.querySelector('h3') ? 29 : 72),
    })
    const reads = () =>
      vi
        .mocked(endpoints.listTickets)
        .mock.calls.filter(([, p]) => p.group === 'closed' && p.offset === 50)
        .length
    try {
      renderAt('/tickets')
      expect(await screen.findByText('Closed 59')).toBeInTheDocument()
      const pane = screen
        .getByText('Closed 59')
        .closest<HTMLElement>('.overflow-y-auto')!
      scrollPane(pane, 0)
      await act(async () => {
        await new Promise((r) => setTimeout(r, 20))
      })
      expect(reads()).toBe(0)
      expect(screen.queryByText('Closed 0')).not.toBeInTheDocument()
      scrollPane(pane, 100_000)
      await waitFor(() => expect(reads()).toBe(1))
      expect(await screen.findByText('Closed 0')).toBeInTheDocument()
      const pinned = within(
        document.querySelector<HTMLElement>('[data-sticky]')!,
      ).getByRole('button', { name: /Recently closed/ })
      expect(pinned).not.toHaveAttribute('tabindex')
    } finally {
      spy.mockRestore()
    }
  })

  it('collapses a group and remembers it', async () => {
    renderAt('/tickets')
    await screen.findByText('Old work')
    const toggle = screen.getByRole('button', { name: /Recently closed/ })
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(toggle)
    await waitFor(() =>
      expect(screen.queryByText('Old work')).not.toBeInTheDocument(),
    )
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(screen.getByText('Busy')).toBeInTheDocument()
    expect(window.localStorage.setItem).toHaveBeenCalledWith(
      'imbi.tasks.collapsed',
      '["closed"]',
    )
    fireEvent.click(toggle)
    expect(await screen.findByText('Old work')).toBeInTheDocument()
  })

  it('keeps the header of the group in view at the top', async () => {
    renderAt('/tickets')
    const scroller = (await screen.findByText('Busy')).closest<HTMLElement>(
      '.overflow-y-auto',
    )!
    expect(document.querySelector('[data-sticky]')).toBeNull()
    fireScroll(scroller, { target: { scrollTop: 200 } })
    await waitFor(() =>
      expect(document.querySelector('[data-sticky]')).toBeInTheDocument(),
    )
    const pinned = within(
      document.querySelector<HTMLElement>('[data-sticky]')!,
    ).getByRole('button', { hidden: true })
    expect(pinned).toHaveAttribute('aria-expanded', 'true')
    expect(pinned).toHaveAttribute('tabindex', '-1')
    fireScroll(scroller, { target: { scrollTop: 0 } })
    await waitFor(() =>
      expect(document.querySelector('[data-sticky]')).toBeNull(),
    )
  })

  it('reveals the selected task when the page opens', async () => {
    vi.mocked(window.localStorage.getItem).mockImplementation((key) =>
      key === 'imbi.tasks.collapsed' ? '["input"]' : null,
    )
    vi.mocked(endpoints.getTicketPosition).mockResolvedValue({
      group: 'input',
      index: 1,
    })
    try {
      renderAt('/tickets/acme/T-3?agent=agt-1')
      await waitFor(() => expect(inboxTitles()).toContain('Apply the fix'))
      expect(endpoints.getTicketPosition).toHaveBeenCalledTimes(1)
      expect(endpoints.getTicketPosition).toHaveBeenCalledWith(
        'acme',
        'T-3',
        expect.objectContaining({ agent_id: ['agt-1'] }),
      )
    } finally {
      vi.mocked(window.localStorage.getItem).mockReturnValue(null)
    }
  })

  it('reveals the selected task on demand, opening its group', async () => {
    vi.mocked(endpoints.getTicketPosition).mockResolvedValue({
      group: 'input',
      index: 1,
    })
    renderAt('/tickets/acme/T-3')
    await waitFor(() => expect(inboxTitles()).toContain('Apply the fix'))
    fireEvent.click(
      screen.getByRole('button', { expanded: true, name: /Human input/i }),
    )
    await waitFor(() => expect(inboxTitles()).not.toContain('Apply the fix'))
    fireEvent.click(screen.getByRole('button', { name: 'Reveal in list' }))
    await waitFor(() => expect(inboxTitles()).toContain('Apply the fix'))
    expect(endpoints.getTicketPosition).toHaveBeenCalledTimes(2)
  })

  it('keeps collapse changes made while a reveal waits', async () => {
    vi.mocked(window.localStorage.getItem).mockImplementation((key) =>
      key === 'imbi.tasks.collapsed' ? '["input"]' : null,
    )
    let found!: (at: Position) => void
    vi.mocked(endpoints.getTicketPosition).mockReturnValue(
      new Promise((resolve) => {
        found = resolve
      }),
    )
    try {
      renderAt('/tickets/acme/T-3')
      await screen.findByText('Old work')
      fireEvent.click(screen.getByRole('button', { name: /Recently closed/ }))
      await waitFor(() =>
        expect(screen.queryByText('Old work')).not.toBeInTheDocument(),
      )
      await act(async () => found({ group: 'input', index: 1 }))
      await waitFor(() => expect(inboxTitles()).toContain('Apply the fix'))
      expect(screen.queryByText('Old work')).not.toBeInTheDocument()
      expect(window.localStorage.setItem).toHaveBeenLastCalledWith(
        'imbi.tasks.collapsed',
        '["closed"]',
      )
    } finally {
      vi.mocked(window.localStorage.getItem).mockReturnValue(null)
    }
  })

  it('ignores a reveal for a task no longer selected', async () => {
    vi.mocked(window.localStorage.getItem).mockImplementation((key) =>
      key === 'imbi.tasks.collapsed' ? '["input"]' : null,
    )
    let found!: (at: Position) => void
    vi.mocked(endpoints.getTicketPosition).mockReturnValue(
      new Promise((resolve) => {
        found = resolve
      }),
    )
    try {
      renderAt('/tickets/acme/T-3')
      fireEvent.click(await screen.findByText('Busy'))
      await waitFor(() =>
        expect(window.location.pathname).toMatch(/^\/tickets\/acme\/T-4/),
      )
      await act(async () => found({ group: 'input', index: 1 }))
      expect(inboxTitles()).not.toContain('Apply the fix')
      expect(
        screen.getByRole('button', { name: /Human input/i }),
      ).toHaveAttribute('aria-expanded', 'false')
    } finally {
      vi.mocked(window.localStorage.getItem).mockReturnValue(null)
    }
  })

  it('does not reveal on load without a selected task', async () => {
    renderAt('/tickets')
    await screen.findByText('Busy')
    expect(endpoints.getTicketPosition).not.toHaveBeenCalled()
    expect(
      screen.getByRole('button', { name: 'Reveal in list' }),
    ).toBeDisabled()
  })

  it('opens with the groups collapsed last time', async () => {
    vi.mocked(window.localStorage.getItem).mockImplementation((key) =>
      key === 'imbi.tasks.collapsed' ? '["closed","input"]' : null,
    )
    try {
      renderAt('/tickets')
      await screen.findByText('Busy')
      expect(screen.queryByText('Old work')).not.toBeInTheDocument()
      expect(screen.queryByText('Apply the fix')).not.toBeInTheDocument()
      expect(endpoints.listTickets).not.toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ group: 'closed' }),
        expect.anything(),
      )
    } finally {
      vi.mocked(window.localStorage.getItem).mockReturnValue(null)
    }
  })

  it('does not read a failed page again until Retry', async () => {
    let fail = true
    const served = vi.mocked(endpoints.listTickets).getMockImplementation()!
    vi.mocked(endpoints.listTickets).mockImplementation(
      async (org, params, signal) => {
        if (params.group === 'running' && fail) throw new Error('boom')
        return served(org, params, signal)
      },
    )
    renderAt('/tickets')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Could not load ticketsboom',
    )
    const reads = () =>
      vi
        .mocked(endpoints.listTickets)
        .mock.calls.filter(([, p]) => p.group === 'running').length
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50))
    })
    const failedReads = reads()
    expect(screen.getByText('Old work')).toBeInTheDocument()
    fail = false
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Busy')).toBeInTheDocument()
    expect(reads()).toBe(failedReads + 1)
  })

  it('keeps the loaded rows when the list refreshes', async () => {
    vi.mocked(endpoints.resolveTicketRequest).mockResolvedValue({})
    renderAt('/tickets/acme/T-3/input')
    const row = await screen.findByText('Old work')
    const reads = () =>
      vi
        .mocked(endpoints.listTickets)
        .mock.calls.filter(([, params]) => params.group === 'closed').length
    const before = reads()
    // An answer refreshes the inbox.
    fireEvent.click(await screen.findByRole('radio', { name: 'yes' }))
    fireEvent.click(screen.getByRole('button', { name: 'Send answer' }))
    await waitFor(() => expect(reads()).toBeGreaterThan(before))
    expect(screen.getByText('Old work')).toBe(row)
  })

  it('filters by text and by my tasks on the server', async () => {
    renderAt('/tickets')
    await screen.findByText('Busy')
    fireEvent.change(screen.getByLabelText('Filter tickets'), {
      target: { value: 'billing' },
    })
    await waitFor(() =>
      expect(endpoints.listTickets).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ q: 'billing' }),
        expect.anything(),
      ),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }))
    fireEvent.click(
      await screen.findByRole('option', { name: 'Assigned to me' }),
    )
    await waitFor(() =>
      expect(endpoints.listTickets).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ mine: true, q: 'billing' }),
        expect.anything(),
      ),
    )
    expect(screen.getByText('Assignee is')).toBeInTheDocument()
    expect(window.location.search).toBe('?assignee=me&q=billing')
  })

  it('names each assignee, with the domain when two share a name', async () => {
    serve([
      task({
        id: 'own-1',
        owner: 'pat@example.com',
        short_id: 'T-5',
        title: 'A',
      }),
      task({
        id: 'own-2',
        owner: 'pat@other.example',
        short_id: 'T-6',
        title: 'B',
      }),
      task({
        agent_id: null,
        assignee: 'lee@example.com',
        assignee_kind: 'person',
        id: 'own-3',
        owner: 'sam@example.com',
        short_id: 'T-7',
        title: 'C',
      }),
    ])
    renderAt('/tickets')
    expect((await screen.findByText('A')).closest('a')).toHaveTextContent(
      'Owned by pat@example.com',
    )
    // A person ticket names its assignee too.
    expect(screen.getByText('C').closest('a')).toHaveTextContent(
      'Assigned to lee@example.com',
    )
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }))
    fireEvent.click(await screen.findByRole('option', { name: 'Assignee' }))
    expect(
      await screen.findByRole('option', { name: 'pat@example.com' }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('option', { name: 'pat@other.example' }),
    ).toBeInTheDocument()
    expect(screen.getByRole('option', { name: 'lee' })).toBeInTheDocument()
  })

  it('marks the parts of a task that the search matched', async () => {
    serve([
      task({
        highlights: [
          {
            field: 'title',
            parts: [
              { match: false, text: 'Fix the ' },
              { match: true, text: 'billing' },
              { match: false, text: ' job' },
            ],
          },
          {
            field: 'agent',
            id: 'agt-1',
            parts: [
              { match: true, text: 'Bill' },
              { match: false, text: 'ing bot' },
            ],
          },
        ],
        short_id: 'T-9',
        title: 'Fix the billing job',
      }),
    ])
    renderAt('/tickets')
    const row = await screen.findByRole('link', { name: /T-9/ })
    expect(
      [...row.querySelectorAll('[data-search-match]')].map(
        (match) => match.textContent,
      ),
    ).toEqual(['billing', 'Bill'])
    expect(row).toHaveTextContent('Fix the billing job')
    expect(row).toHaveTextContent('Billing bot')
  })

  it('filters open states without reading the closed tasks', async () => {
    renderAt('/tickets')
    await screen.findByText('Busy')
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }))
    fireEvent.click(await screen.findByRole('option', { name: 'State' }))
    fireEvent.click(await screen.findByRole('option', { name: 'Running' }))
    await waitFor(() =>
      expect(screen.queryByText('Apply the fix')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Busy')).toBeInTheDocument()
    expect(screen.queryByText('Old work')).not.toBeInTheDocument()
    expect(screen.getByText('1 ticket')).toBeInTheDocument()
    expect(window.location.search).toBe('?state=running')
  })

  it('shows a paused task with an open request under Needs input', async () => {
    renderAt('/tickets?state=blocked')
    await screen.findByText('Waiting longest')
    expect(screen.getByText('Apply the fix')).toBeInTheDocument()
    expect(screen.queryByText('Busy')).not.toBeInTheDocument()
  })

  it('keeps the filters and search text after a visit to another page', async () => {
    window.history.pushState({}, '', '/tickets?state=closed')
    render(
      <>
        <Link to="/elsewhere">Away</Link>
        <Link to="/tickets">Back to tickets</Link>
        <Routes>
          <Route
            element={<TasksPage />}
            path="/tickets/:slug?/:action?/:tab?"
          />
          <Route element={<p>Elsewhere</p>} path="/elsewhere" />
        </Routes>
      </>,
    )
    await screen.findByText('Old work')
    fireEvent.change(screen.getByLabelText('Filter tickets'), {
      target: { value: 'billing' },
    })
    await waitFor(() => expect(window.location.search).toContain('q=billing'))
    fireEvent.click(screen.getByRole('link', { name: 'Away' }))
    await screen.findByText('Elsewhere')
    fireEvent.click(screen.getByRole('link', { name: 'Back to tickets' }))
    expect(await screen.findByLabelText('Filter tickets')).toHaveValue(
      'billing',
    )
    await waitFor(() =>
      expect(window.location.search).toBe('?state=closed&q=billing'),
    )
  })

  it('reads the filters from the address', async () => {
    renderAt('/tickets?state=closed')
    await screen.findByText('Old work')
    expect(screen.queryByText('Busy')).not.toBeInTheDocument()
    expect(endpoints.listTickets).not.toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ status: expect.arrayContaining(['running']) }),
      expect.anything(),
    )
    expect(screen.getByText('Closed')).toBeInTheDocument()
  })

  it('filters by agents on the server and removes them from the chip', async () => {
    vi.mocked(endpoints.listAgents).mockResolvedValue([
      agent(),
      { ...agent(), id: 'agt-2', name: 'Shipper' },
    ])
    renderAt('/tickets')
    await screen.findByText('Busy')
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }))
    fireEvent.click(await screen.findByRole('option', { name: 'Agent' }))
    fireEvent.click(await screen.findByRole('option', { name: 'Mender' }))
    fireEvent.click(await screen.findByRole('option', { name: 'Shipper' }))
    await waitFor(() =>
      expect(endpoints.listTickets).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ agent_id: ['agt-1', 'agt-2'] }),
        expect.anything(),
      ),
    )
    expect(window.location.search).toBe('?agent=agt-1&agent=agt-2')
    expect(screen.getByRole('option', { name: 'Shipper' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    fireEvent.click(
      screen.getByRole('button', { name: 'Remove the Agent filter' }),
    )
    await waitFor(() => expect(window.location.search).toBe(''))
  })

  it('filters by team and by a custom field on the server', async () => {
    vi.mocked(endpoints.listTeams).mockResolvedValue([
      { name: 'Platform', slug: 'platform' },
    ] as Awaited<ReturnType<typeof endpoints.listTeams>>)
    vi.mocked(endpoints.getTicketSchema).mockResolvedValue({
      filterable: [
        { field: 'notes', type: 'string' },
        { enum: ['sev1', 'sev2'], field: 'severity', title: 'Severity' },
      ],
      sections: [],
    })
    renderAt('/tickets')
    await screen.findByText('Busy')
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }))
    // Only a field with a fixed set of values is a filter.
    expect(screen.queryByRole('option', { name: 'notes' })).toBeNull()
    fireEvent.click(await screen.findByRole('option', { name: 'Team' }))
    fireEvent.click(await screen.findByRole('option', { name: 'Platform' }))
    fireEvent.keyDown(screen.getByPlaceholderText('Team…'), {
      key: 'Backspace',
    })
    fireEvent.click(await screen.findByRole('option', { name: 'Severity' }))
    fireEvent.click(await screen.findByRole('option', { name: 'sev1' }))
    fireEvent.click(await screen.findByRole('option', { name: 'sev2' }))
    await waitFor(() =>
      expect(endpoints.listTickets).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({
          filter: ['severity:in:sev1,sev2'],
          team: ['platform'],
        }),
        expect.anything(),
      ),
    )
    expect(window.location.search).toBe(
      '?team=platform&filter=severity%3Ain%3Asev1%2Csev2',
    )
  })

  it('does not send a field that the list cannot filter on now', async () => {
    vi.mocked(endpoints.getTicketSchema).mockResolvedValue({
      filterable: [{ enum: ['sev1'], field: 'severity' }],
      sections: [],
    })
    renderAt('/tickets?filter=gone%3Ain%3Ax&filter=severity%3Ain%3Asev1')
    await waitFor(() =>
      expect(endpoints.listTickets).toHaveBeenLastCalledWith(
        'acme',
        expect.objectContaining({ filter: ['severity:in:sev1'] }),
        expect.anything(),
      ),
    )
  })

  it('finds a value by typing on the field list', async () => {
    renderAt('/tickets')
    await screen.findByText('Busy')
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }))
    fireEvent.change(await screen.findByPlaceholderText('Filter by…'), {
      target: { value: 'pause' },
    })
    fireEvent.click(await screen.findByRole('option', { name: 'State Paused' }))
    await waitFor(() => expect(window.location.search).toBe('?state=paused'))
    expect(
      screen.getByRole('option', { name: 'State Paused' }),
    ).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(screen.getByRole('option', { name: 'State Paused' }))
    await waitFor(() => expect(window.location.search).toBe(''))
  })

  it('matches menu values by substring, not by scattered letters', async () => {
    renderAt('/tickets')
    await screen.findByText('Busy')
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }))
    fireEvent.change(await screen.findByPlaceholderText('Filter by…'), {
      target: { value: 'rng' },
    })
    expect(await screen.findByText('No matches.')).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'State:Running' })).toBeNull()
  })

  it('follows a link to other filters', async () => {
    renderAt('/tickets?state=closed')
    await screen.findByText('Old work')
    act(() => {
      window.history.pushState({}, '', '/tickets?state=running')
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
    await waitFor(() =>
      expect(screen.queryByText('Old work')).not.toBeInTheDocument(),
    )
    expect(await screen.findByText('Busy')).toBeInTheDocument()
    expect(window.location.search).toBe('?state=running')
  })

  it('clears the filters on Back to an address without them', async () => {
    renderAt('/tickets?state=closed')
    await screen.findByText('Old work')
    act(() => {
      window.history.pushState({ idx: 1, key: 'back' }, '', '/tickets')
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
    expect(await screen.findByText('Busy')).toBeInTheDocument()
    expect(window.location.search).toBe('')
  })

  it('keeps the last filters on a direct visit with no filter query', async () => {
    window.sessionStorage.setItem('imbi.tickets.filters', '?state=closed')
    renderAt('/tickets')
    await screen.findByText('Old work')
    expect(screen.queryByText('Busy')).not.toBeInTheDocument()
    await waitFor(() => expect(window.location.search).toBe('?state=closed'))
  })

  it('starts with my tickets and keeps the filter cleared', async () => {
    window.sessionStorage.removeItem('imbi.tickets.filters')
    const { unmount } = renderAt('/tickets')
    await screen.findByText('Busy')
    expect(window.location.search).toBe('?assignee=me')
    expect(endpoints.countTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ mine: true }),
      expect.anything(),
    )
    expect(endpoints.countTickets).not.toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ mine: false }),
      expect.anything(),
    )
    fireEvent.click(
      screen.getByRole('button', { name: 'Remove the Assignee filter' }),
    )
    await waitFor(() => expect(window.location.search).toBe(''))
    unmount()
    renderAt('/tickets')
    await screen.findByText('Busy')
    expect(window.location.search).toBe('')
  })

  it('keeps the filter cleared when session storage is blocked', async () => {
    const blocked = vi
      .spyOn(window, 'sessionStorage', 'get')
      .mockImplementation(() => {
        throw new Error('blocked')
      })
    try {
      renderAt('/tickets')
      await screen.findByText('Busy')
      fireEvent.click(
        screen.getByRole('button', { name: 'Remove the Assignee filter' }),
      )
      await waitFor(() =>
        expect(endpoints.countTickets).toHaveBeenLastCalledWith(
          'acme',
          expect.objectContaining({ mine: false }),
          expect.anything(),
        ),
      )
      expect(window.location.search).toBe('')
    } finally {
      blocked.mockRestore()
    }
  })

  it('says how to see all tickets when I have none', async () => {
    window.sessionStorage.removeItem('imbi.tickets.filters')
    serve([])
    renderAt('/tickets')
    expect(
      await screen.findByText(/^You have no tickets\. Remove the Assignee/),
    ).toBeInTheDocument()
  })

  it('opens a link with search text and run groups', async () => {
    renderAt('/tickets?q=fix&group=run')
    const box = await screen.findByLabelText('Filter tickets')
    expect(box).toHaveValue('fix')
    await waitFor(() =>
      expect(endpoints.countTickets).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ group_by: 'run', q: 'fix' }),
        expect.anything(),
      ),
    )
    fireEvent.change(box, { target: { value: 'deploy' } })
    await waitFor(() =>
      expect(window.location.search).toBe('?q=deploy&group=run'),
    )
  })

  it('clears the search that Back restored, before the delay ends', async () => {
    renderAt('/tickets?assignee=me')
    const box = await screen.findByLabelText('Filter tickets')
    act(() => {
      window.history.pushState(
        { idx: 1, key: 'back' },
        '',
        '/tickets?assignee=me&q=fix',
      )
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
    await waitFor(() => expect(box).toHaveValue('fix'), { interval: 5 })
    fireEvent.change(box, { target: { value: '' } })
    await waitFor(() => expect(window.location.search).toBe('?assignee=me'))
    expect(box).toHaveValue('')
  })

  it('keeps the filters when a task opens', async () => {
    renderAt('/tickets?state=blocked')
    fireEvent.click(await screen.findByText('Apply the fix'))
    await waitFor(() =>
      expect(window.location.pathname).toMatch(/^\/tickets\/acme\/T-3/),
    )
    expect(window.location.search).toBe('?state=blocked')
  })

  it('answers a feedback request', async () => {
    vi.mocked(endpoints.resolveTicketRequest).mockResolvedValue({})
    renderAt('/tickets/acme/T-3/input')
    fireEvent.click(await screen.findByRole('radio', { name: 'yes' }))
    fireEvent.click(screen.getByRole('button', { name: 'Send answer' }))
    await waitFor(() =>
      expect(endpoints.resolveTicketRequest).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'req-1',
        { answer: 'yes', status: 'answered' },
      ),
    )
  })

  it('sends a written answer instead of an option', async () => {
    vi.mocked(endpoints.resolveTicketRequest).mockResolvedValue({})
    renderAt('/tickets/acme/T-3/input')
    fireEvent.click(await screen.findByRole('radio', { name: 'yes' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Answer' }), {
      target: { value: 'only on Fridays' },
    })
    expect(screen.getByRole('radio', { name: 'yes' })).not.toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: 'Send answer' }))
    await waitFor(() =>
      expect(endpoints.resolveTicketRequest).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'req-1',
        { answer: 'only on Fridays', status: 'answered' },
      ),
    )
  })

  it('asks for an answer before sending', async () => {
    renderAt('/tickets/acme/T-3/input')
    fireEvent.click(await screen.findByRole('button', { name: 'Send answer' }))
    expect(
      await screen.findByText('Pick an answer or write one.'),
    ).toBeVisible()
    expect(endpoints.resolveTicketRequest).not.toHaveBeenCalled()
  })

  it('sends an answer once while it is pending', async () => {
    vi.mocked(endpoints.resolveTicketRequest).mockReturnValue(
      new Promise(() => {}),
    )
    renderAt('/tickets/acme/T-3/input')
    fireEvent.click(await screen.findByRole('radio', { name: 'yes' }))
    const send = screen.getByRole('button', { name: 'Send answer' })
    fireEvent.click(send)
    await waitFor(() => expect(send).toBeDisabled())
    const form = send.closest('form')
    if (!form) throw new Error('no form')
    fireEvent.submit(form)
    fireEvent.submit(form)
    await new Promise((done) => setTimeout(done, 50))
    expect(endpoints.resolveTicketRequest).toHaveBeenCalledTimes(1)
  })

  it('sends an answer again after a failure', async () => {
    vi.mocked(endpoints.resolveTicketRequest)
      .mockRejectedValueOnce(new ApiError(500, 'Server Error', {}))
      .mockResolvedValueOnce({})
    renderAt('/tickets/acme/T-3/input')
    fireEvent.click(await screen.findByRole('radio', { name: 'yes' }))
    const send = screen.getByRole('button', { name: 'Send answer' })
    fireEvent.click(send)
    expect(await screen.findByRole('alert')).toBeInTheDocument()
    await waitFor(() => expect(send).toBeEnabled())
    fireEvent.click(send)
    await waitFor(() =>
      expect(endpoints.resolveTicketRequest).toHaveBeenCalledTimes(2),
    )
  })

  it('collapses a request that someone else resolved (I4)', async () => {
    vi.mocked(endpoints.resolveTicketRequest).mockRejectedValue(
      new ApiError(409, 'Conflict', {
        detail: {
          error: 'request_resolved',
          message: 'Request req-1 is answered by pat@example.com',
          resolved_at: '2026-10-08T12:00:05Z',
          resolved_by: 'pat@example.com',
          status: 'answered',
        },
      }),
    )
    renderAt('/tickets/acme/T-3/input')
    fireEvent.click(await screen.findByRole('radio', { name: 'no' }))
    fireEvent.click(screen.getByRole('button', { name: 'Send answer' }))
    expect(await screen.findByText('pat@example.com')).toBeInTheDocument()
    expect(screen.queryByRole('radio', { name: 'yes' })).not.toBeInTheDocument()
    expect(screen.queryByText('Waiting on you')).not.toBeInTheDocument()
  })

  it('renders Signals and checks (J2)', async () => {
    const log = [
      ...LOG,
      event(4, 'check.reported', {
        baseline: '120ms',
        delta: 38,
        name: 'p95 latency',
        source: 'grafana',
        value: '158ms',
        verdict: 'fail',
      }),
      event(5, 'check.reported', { name: 'tests', verdict: 'pending' }),
      event(6, 'check.reported', {
        name: 'smoke',
        timed_out: true,
        verdict: 'fail',
      }),
    ]
    vi.mocked(endpoints.listTicketEvents).mockImplementation(
      async (_org, _id, afterSeq) => log.filter((e) => e.seq > afterSeq),
    )
    renderAt('/tickets/acme/T-3/checks')
    const row = (await screen.findByText('p95 latency')).closest(
      '[role="listitem"]',
    )!
    expect(within(row).getByText('Failing')).toBeInTheDocument()
    expect(within(row).getByText('158ms')).toBeInTheDocument()
    expect(
      within(row).getByText('delta +38 · baseline 120ms · source grafana'),
    ).toBeInTheDocument()
    const other = screen.getByText('tests').closest('[role="listitem"]')!
    expect(within(other).getByText('Running')).toBeInTheDocument()
    expect(within(other).getByText(/^started/)).toBeInTheDocument()
    expect(within(other).getByText('—')).toBeInTheDocument()
    const late = screen.getByText('smoke').closest('[role="listitem"]')!
    expect(within(late).getByText('No result')).toBeInTheDocument()
    expect(
      screen.getByRole('tab', { name: 'Signals and checks2 failing' }),
    ).toHaveAttribute('aria-selected', 'true')
  })

  describe('Trajectory', () => {
    const log = [
      ...LOG,
      event(4, 'usage.reported', { tokens_in: 3, tokens_out: 40 }),
      event(5, 'turn', { body: 'Look first.', kind: 'thinking' }),
      event(6, 'tool.called', {
        arguments: { command: 'uv run pytest -q' },
        call_id: 'bash-1',
        duration_ms: 900,
        is_error: true,
        result: '1 failed, 3 passed',
        tool: 'Bash',
      }),
      event(
        7,
        'tool.called',
        { call_id: 'grep-1', parent_call_id: 'task-1', tool: 'Grep' },
        { actor_kind: 'subagent' },
      ),
      event(8, 'tool.called', {
        arguments: { description: 'Find calls', subagent_type: 'search' },
        call_id: 'task-1',
        result: 'Two call sites.',
        tool: 'Task',
      }),
      event(9, 'phase.changed', { phase: 'fix' }),
    ]

    beforeEach(() => {
      vi.mocked(endpoints.listTicketEvents).mockImplementation(
        async (_org, _id, afterSeq) => log.filter((e) => e.seq > afterSeq),
      )
    })

    async function ledgerRows() {
      const grid = await screen.findByRole('grid', { name: 'Trajectory' })
      await within(grid).findByText('Phase fix')
      return within(grid).getAllByRole('row')
    }

    it('shows every record with its DSH kind', async () => {
      renderAt('/tickets/acme/T-3/trajectory')
      const rows = await ledgerRows()
      expect(rows.map((r) => r.dataset.kind)).toEqual([
        'user',
        'assistant',
        'context',
        'assistant',
        'tool',
        'tool',
        'subtool',
        'system',
      ])
      expect(within(rows[1]).getByText('I read the task.')).toBeInTheDocument()
      expect(
        within(rows[4]).getByText('1 failed, 3 passed'),
      ).toBeInTheDocument()
      expect(screen.getByRole('radio', { name: 'Trajectory' })).toHaveAttribute(
        'aria-checked',
        'true',
      )
      expect(
        screen.getByRole('tab', { name: `Activity${rows.length}` }),
      ).toHaveAttribute('aria-selected', 'true')
    })

    it('searches the trajectory', async () => {
      renderAt('/tickets/acme/T-3/trajectory')
      await ledgerRows()
      fireEvent.change(
        screen.getByRole('searchbox', { name: 'Search trajectory' }),
        { target: { value: 'pytest' } },
      )
      const grid = screen.getByRole('grid', { name: 'Trajectory' })
      expect(within(grid).getAllByRole('row')).toHaveLength(1)
    })

    it('selects the record of a #e link and opens the inspector', async () => {
      renderAt('/tickets/acme/T-3/trajectory#e6')
      const rows = await ledgerRows()
      await waitFor(() =>
        expect(rows[4]).toHaveAttribute('aria-selected', 'true'),
      )
      expect(
        screen.getByRole('complementary', { name: 'Inspector' }),
      ).toHaveTextContent('Failed')
    })

    it('sends an old Log link to the Trajectory', async () => {
      renderAt('/tickets/acme/T-3/log#e6')
      expect(
        await screen.findByRole('radio', { name: /^Trajectory/ }),
      ).toHaveAttribute('aria-checked', 'true')
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
      )
      expect(window.location.hash).toBe('#e6')
    })

    it('sends an old Conversation event link to the Trajectory', async () => {
      renderAt('/tickets/acme/T-3/conversation#e2')
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
      )
      expect(window.location.hash).toBe('#e2')
    })

    it('sends an Activity event link to the Trajectory', async () => {
      renderAt('/tickets/acme/T-3/activity#e6')
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
      )
      expect(window.location.hash).toBe('#e6')
      const rows = await ledgerRows()
      await waitFor(() =>
        expect(rows[4]).toHaveAttribute('aria-selected', 'true'),
      )
    })

    it('opens an old Actions taken link on the Conversation', async () => {
      renderAt('/tickets/acme/T-3/actions')
      expect(
        await screen.findByRole('radio', { name: /^Conversation/ }),
      ).toHaveAttribute('aria-checked', 'true')
    })

    it('shows a Trajectory event in the Conversation', async () => {
      renderAt('/tickets/acme/T-3/trajectory#e6')
      const rows = await ledgerRows()
      await waitFor(() =>
        expect(rows[4]).toHaveAttribute('aria-selected', 'true'),
      )
      fireEvent.click(
        screen.getByRole('button', { name: 'Show in conversation' }),
      )
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/conversation'),
      )
      expect(window.location.hash).toBe('')
      await waitFor(() =>
        expect(document.querySelector('[data-flash]')).toBeInTheDocument(),
      )
    })

    it('inspects a Conversation call in the Trajectory', async () => {
      renderAt('/tickets/acme/T-3/conversation')
      fireEvent.click(await screen.findByRole('radio', { name: 'Verbose' }))
      fireEvent.click(
        await screen.findByRole('button', { name: /Bash uv run pytest -q/ }),
      )
      fireEvent.click(
        screen.getByRole('button', { name: 'Open Bash in the trajectory' }),
      )
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
      )
      expect(window.location.hash).toBe('#e6')
      const rows = await ledgerRows()
      await waitFor(() =>
        expect(rows[4]).toHaveAttribute('aria-selected', 'true'),
      )
      expect(
        screen.getByRole('complementary', { name: 'Inspector' }),
      ).toHaveTextContent('Failed')
    })

    it('goes Back from an inspection to the Conversation', async () => {
      renderAt('/tickets/acme/T-3/activity')
      fireEvent.click(await screen.findByRole('radio', { name: 'Verbose' }))
      fireEvent.click(
        await screen.findByRole('button', { name: /Bash uv run pytest -q/ }),
      )
      fireEvent.click(
        screen.getByRole('button', { name: 'Open Bash in the trajectory' }),
      )
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
      )
      await ledgerRows()
      window.history.back()
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/conversation'),
      )
      await waitFor(() =>
        expect(
          screen.getByRole('radio', { name: /^Conversation/ }),
        ).toHaveAttribute('aria-checked', 'true'),
      )
    })

    it('inspects a subagent call in the Trajectory', async () => {
      renderAt('/tickets/acme/T-3/conversation')
      fireEvent.click(await screen.findByRole('radio', { name: 'Verbose' }))
      fireEvent.click(await screen.findByRole('button', { name: /Find calls/ }))
      fireEvent.click(await screen.findByRole('button', { name: /^Grep/ }))
      fireEvent.click(
        screen.getByRole('button', { name: 'Open Grep in the trajectory' }),
      )
      await waitFor(() => expect(window.location.hash).toBe('#e7'))
      const rows = await ledgerRows()
      await waitFor(() =>
        expect(rows[6]).toHaveAttribute('aria-selected', 'true'),
      )
    })

    it('shows a Statistics turn in the Conversation', async () => {
      renderAt('/tickets/acme/T-3/statistics')
      fireEvent.click(
        await screen.findByRole('button', {
          name: 'Turn 1: show in conversation',
        }),
      )
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/conversation'),
      )
      await waitFor(() =>
        expect(document.querySelector('[data-flash]')).toBeInTheDocument(),
      )
    })

    it('opens a Statistics step in the Trajectory', async () => {
      renderAt('/tickets/acme/T-3/statistics')
      const [open] = await screen.findAllByRole('button', {
        name: /: open in trajectory$/,
      })
      fireEvent.click(open)
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
      )
      expect(window.location.hash).toMatch(/^#e\d+$/)
    })

    it('opens Activity on the view used last', async () => {
      vi.mocked(window.localStorage.getItem).mockImplementation((key) =>
        key === 'imbi.task.view' ? '"statistics"' : null,
      )
      try {
        renderAt('/tickets/acme/T-3/overview')
        fireEvent.mouseDown(
          await screen.findByRole('tab', { name: /^Activity/ }),
        )
        await waitFor(() =>
          expect(window.location.pathname).toBe('/tickets/acme/T-3/statistics'),
        )
      } finally {
        vi.mocked(window.localStorage.getItem).mockReturnValue(null)
      }
    })

    it('switches the Activity view from the toolbar', async () => {
      renderAt('/tickets/acme/T-3/conversation')
      fireEvent.click(await screen.findByRole('radio', { name: /^Trajectory/ }))
      await waitFor(() =>
        expect(window.location.pathname).toBe('/tickets/acme/T-3/trajectory'),
      )
      expect(window.localStorage.setItem).toHaveBeenCalledWith(
        'imbi.task.view',
        '"trajectory"',
      )
    })
  })

  it('shows the reply box only in the Conversation view', async () => {
    renderAt('/tickets/acme/T-3/conversation')
    expect(await screen.findByLabelText('Reply')).toBeInTheDocument()
  })

  it.each(['overview', 'trajectory', 'statistics'])(
    'has no reply box on %s',
    async (tab) => {
      renderAt(`/tickets/acme/T-3/${tab}`)
      await screen.findByRole('tab', { name: /Overview/ })
      expect(screen.queryByLabelText('Reply')).not.toBeInTheDocument()
    },
  )

  it('shows the report of the agent on the overview', async () => {
    vi.mocked(endpoints.listTicketEvents).mockResolvedValue([
      event(1, 'session.opened'),
      event(2, 'turn', { body: 'I opened **PR 12**.', kind: 'text' }),
      event(3, 'session.closed'),
    ])
    renderAt('/tickets/acme/T-3/overview')
    expect(await screen.findByText('Agent report')).toBeInTheDocument()
    expect(await screen.findByText('PR 12')).toBeInTheDocument()
  })

  it('shows and edits the team and the custom fields', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...BLOCKED,
      custom_fields: { old: 'hidden', severity: 'sev2' },
      team: { id: 't-1', name: 'Platform', slug: 'platform' },
    } as typeof BLOCKED)
    vi.mocked(endpoints.getTicketSchema).mockResolvedValue({
      sections: [
        {
          name: 'Incident',
          properties: { severity: { title: 'Severity', type: 'string' } },
          slug: 'incident',
        },
      ],
    })
    vi.mocked(endpoints.updateTicket).mockResolvedValue(BLOCKED)
    vi.mocked(endpoints.listTeams).mockResolvedValue([
      { name: 'Platform', slug: 'platform' },
    ] as Awaited<ReturnType<typeof endpoints.listTeams>>)
    renderAt('/tickets/acme/T-3/overview')
    expect(await screen.findByText('Severity')).toBeInTheDocument()
    expect(screen.getByText('sev2')).toBeInTheDocument()
    // A value that no blueprint declares now stays hidden.
    expect(screen.queryByText('hidden')).toBeNull()
    expect(endpoints.getTicketSchema).toHaveBeenCalledWith(
      'acme',
      { label: [], priority: 'normal', type: 'task' },
      expect.anything(),
    )
    const team = await screen.findByRole('combobox', { name: 'Team' })
    await waitFor(() => expect(team).toHaveTextContent('Platform'))
    fireEvent.click(team)
    fireEvent.click(await screen.findByRole('option', { name: 'No team' }))
    await waitFor(() =>
      expect(endpoints.updateTicket).toHaveBeenCalledWith('acme', 'T-3', {
        team: null,
      }),
    )
  })

  it('renders a Markdown custom field in its own card and saves it', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...BLOCKED,
      custom_fields: { design: '## Plan\n\n- one step', severity: 'sev2' },
    } as typeof BLOCKED)
    vi.mocked(endpoints.getTicketSchema).mockResolvedValue({
      sections: [
        {
          name: 'Delivery Stage',
          properties: {
            design: {
              contentMediaType: 'text/markdown',
              title: 'Design',
              type: 'string',
            },
            severity: { title: 'Severity', type: 'string' },
          },
          slug: 'delivery-stage',
        },
      ],
    })
    let save: (t: typeof BLOCKED) => void = () => {}
    vi.mocked(endpoints.updateTicket).mockImplementation(
      () => new Promise((resolve) => (save = resolve)),
    )
    renderAt('/tickets/acme/T-3/overview')
    const heading = await screen.findByRole('heading', { name: 'Plan' })
    const design = screen
      .getByText('Design')
      .closest('.rounded-lg') as HTMLElement
    expect(design).toContainElement(heading)
    expect(within(design).getByText('one step').tagName).toBe('LI')
    // The plain string stays in the Custom fields card; the Markdown
    // field does not show there.
    const custom = screen
      .getByText('Custom fields')
      .closest('.rounded-lg') as HTMLElement
    expect(within(custom).getByText('sev2')).toBeInTheDocument()
    expect(within(custom).queryByText('Design')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Edit Design' }))
    const box = screen.getByRole('textbox', { name: 'Design' })
    expect(box).toHaveValue('## Plan\n\n- one step')
    fireEvent.change(box, { target: { value: '## New' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(box).toHaveAttribute('readonly'))
    expect(endpoints.updateTicket).toHaveBeenCalledWith('acme', 'T-3', {
      custom_fields: { design: '## New' },
    })
    save(BLOCKED)
    await waitFor(() =>
      expect(
        screen.queryByRole('textbox', { name: 'Design' }),
      ).not.toBeInTheDocument(),
    )
  })

  it('clears a Markdown custom field with an empty save', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...BLOCKED,
      custom_fields: { design: '## Plan' },
    } as typeof BLOCKED)
    vi.mocked(endpoints.getTicketSchema).mockResolvedValue({
      sections: [
        {
          name: 'Delivery Stage',
          properties: {
            design: {
              contentMediaType: 'text/markdown',
              title: 'Design',
              type: 'string',
            },
          },
          slug: 'delivery-stage',
        },
      ],
    })
    vi.mocked(endpoints.updateTicket).mockResolvedValue(BLOCKED)
    renderAt('/tickets/acme/T-3/overview')
    await screen.findByRole('heading', { name: 'Plan' })
    fireEvent.click(screen.getByRole('button', { name: 'Edit Design' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Design' }), {
      target: { value: '  ' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(endpoints.updateTicket).toHaveBeenCalledWith('acme', 'T-3', {
        custom_fields: { design: null },
      }),
    )
  })

  it('has no edit button on a Markdown field marked not editable', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...BLOCKED,
      custom_fields: { design: '## Plan' },
    } as typeof BLOCKED)
    vi.mocked(endpoints.getTicketSchema).mockResolvedValue({
      sections: [
        {
          name: 'Delivery Stage',
          properties: {
            design: {
              contentMediaType: 'text/markdown',
              title: 'Design',
              type: 'string',
              'x-ui': { editable: false },
            },
          },
          slug: 'delivery-stage',
        },
      ],
    })
    renderAt('/tickets/acme/T-3/overview')
    await screen.findByRole('heading', { name: 'Plan' })
    expect(
      screen.queryByRole('button', { name: 'Edit Design' }),
    ).not.toBeInTheDocument()
  })

  it('comments on a closed task without a hold', async () => {
    const closed = {
      ...BLOCKED,
      closed_at: '2026-10-08T13:00:00Z',
      outcome: 'done_acted',
      status: 'closed',
    } as const
    vi.mocked(endpoints.getTicket).mockResolvedValue(closed)
    vi.mocked(endpoints.replyTicket).mockResolvedValue(closed)
    renderAt('/tickets/acme/T-3/conversation')
    await screen.findByText('I read the task.')
    expect(
      screen.queryByRole('button', { name: 'Reply and hold' }),
    ).not.toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Reply'), {
      target: { value: 'Shipped in 1.2.3.' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Send reply' }))
    await waitFor(() =>
      expect(endpoints.replyTicket).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'Shipped in 1.2.3.',
        false,
      ),
    )
  })

  it('cancels a task after a confirm', async () => {
    vi.mocked(endpoints.controlTicket).mockResolvedValue({
      ...BLOCKED,
      control: 'cancel',
    })
    renderAt('/tickets/acme/T-3/conversation')
    fireEvent.click(
      await screen.findByRole('button', { name: 'Cancel ticket' }),
    )
    expect(endpoints.controlTicket).not.toHaveBeenCalled()
    fireEvent.click(
      within(screen.getByRole('alertdialog')).getByRole('button', {
        name: 'Cancel ticket',
      }),
    )
    await waitFor(() =>
      expect(endpoints.controlTicket).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'cancel',
      ),
    )
  })

  it('deletes a closed task after a confirm', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue(closedTask(1))
    vi.mocked(endpoints.deleteTicket).mockResolvedValue(undefined)
    renderAt('/tickets/acme/T-11')
    fireEvent.click(
      await screen.findByRole('button', { name: 'Delete ticket' }),
    )
    expect(endpoints.deleteTicket).not.toHaveBeenCalled()
    fireEvent.click(
      within(screen.getByRole('alertdialog')).getByRole('button', {
        name: 'Delete ticket',
      }),
    )
    await waitFor(() =>
      expect(endpoints.deleteTicket).toHaveBeenCalledWith('acme', 'T-11'),
    )
    expect(await screen.findByText('Select a ticket.')).toBeInTheDocument()
  })

  it('has no Delete for an open task', async () => {
    renderAt('/tickets/acme/T-3')
    await screen.findByRole('button', { name: 'Cancel ticket' })
    expect(
      screen.queryByRole('button', { name: 'Delete ticket' }),
    ).not.toBeInTheDocument()
  })

  it('retries a failed task with a note', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...closedTask(1),
      outcome: 'failed_error',
    })
    vi.mocked(endpoints.retryTicket).mockResolvedValue(task())
    renderAt('/tickets/acme/T-11')
    fireEvent.click(await screen.findByRole('button', { name: 'Retry ticket' }))
    fireEvent.change(screen.getByLabelText('Note for the retry'), {
      target: { value: ' Use the new token. ' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() =>
      expect(endpoints.retryTicket).toHaveBeenCalledWith('acme', 'T-11', {
        idempotency_key: expect.any(String),
        note: 'Use the new token.',
      }),
    )
  })

  it('sends the same key when a retry after an error repeats', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...closedTask(1),
      outcome: 'failed_error',
    })
    vi.mocked(endpoints.retryTicket).mockRejectedValue(
      new Error('Network error'),
    )
    renderAt('/tickets/acme/T-11')
    fireEvent.click(await screen.findByRole('button', { name: 'Retry ticket' }))
    const submit = screen.getByRole('button', { name: 'Retry' })
    fireEvent.click(submit)
    await screen.findByRole('alert')
    expect(screen.getByLabelText('Note for the retry')).toHaveAttribute(
      'readonly',
    )
    fireEvent.click(submit)
    await waitFor(() => expect(endpoints.retryTicket).toHaveBeenCalledTimes(2))
    const [first, second] = vi
      .mocked(endpoints.retryTicket)
      .mock.calls.map(([, , body]) => body.idempotency_key)
    expect(first).toEqual(expect.any(String))
    expect(second).toBe(first)
  })

  it('locks the note while a retry is pending', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...closedTask(1),
      outcome: 'failed_error',
    })
    vi.mocked(endpoints.retryTicket).mockReturnValue(new Promise(() => {}))
    renderAt('/tickets/acme/T-11')
    fireEvent.click(await screen.findByRole('button', { name: 'Retry ticket' }))
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() =>
      expect(screen.getByLabelText('Note for the retry')).toHaveAttribute(
        'readonly',
      ),
    )
  })

  it('keeps the note editable after a rejected retry', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...closedTask(1),
      outcome: 'failed_error',
    })
    vi.mocked(endpoints.retryTicket).mockRejectedValue(
      new ApiError(422, 'Unprocessable Entity'),
    )
    renderAt('/tickets/acme/T-11')
    fireEvent.click(await screen.findByRole('button', { name: 'Retry ticket' }))
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await screen.findByRole('alert')
    expect(screen.getByLabelText('Note for the retry')).not.toHaveAttribute(
      'readonly',
    )
  })

  it('has no Retry for a task that did not fail', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue(closedTask(1))
    renderAt('/tickets/acme/T-11')
    await screen.findByRole('button', { name: 'Delete ticket' })
    expect(
      screen.queryByRole('button', { name: 'Retry ticket' }),
    ).not.toBeInTheDocument()
  })

  it('links the workflow run that made the ticket', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...closedTask(1),
      workflow_run: {
        id: 'run-1',
        workflow_name: 'Nightly',
        workflow_slug: 'nightly',
      },
    })
    renderAt('/tickets/acme/T-11')
    expect(
      await screen.findByRole('link', { name: 'Workflow run of Nightly' }),
    ).toHaveAttribute('href', '/agents/workflows/nightly/runs/run-1')
  })

  it('explains why a workflow step ticket has no retry', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue({
      ...closedTask(1),
      origin: {
        kind: 'human',
        node_key: 'fixup',
        user: 'ann@example.com',
        workflow_run_id: 'run-1',
      },
      outcome: 'failed_external',
    })
    renderAt('/tickets/acme/T-11')
    fireEvent.click(await screen.findByRole('button', { name: 'Retry ticket' }))
    const note = await screen.findByRole('note')
    expect(note).toHaveTextContent('Step fixup of workflow run run-1')
    expect(note).toHaveTextContent('Use Retry step on the page of the run')
    expect(note).toHaveTextContent('the run continues from this step')
    expect(
      screen.queryByRole('button', { name: 'Retry' }),
    ).not.toBeInTheDocument()
    expect(endpoints.retryTicket).not.toHaveBeenCalled()
  })

  it('returns focus to Cancel when the confirm closes', async () => {
    renderAt('/tickets/acme/T-3/conversation')
    const button = await screen.findByRole('button', { name: 'Cancel ticket' })
    button.focus()
    fireEvent.click(button)
    fireEvent.click(
      within(screen.getByRole('alertdialog')).getByRole('button', {
        name: 'Cancel',
      }),
    )
    await waitFor(() => expect(button).toHaveFocus())
    expect(endpoints.controlTicket).not.toHaveBeenCalled()
  })

  it('sends Reply and hold', async () => {
    vi.mocked(endpoints.replyTicket).mockResolvedValue(BLOCKED)
    renderAt('/tickets/acme/T-3/conversation')
    fireEvent.change(await screen.findByLabelText('Reply'), {
      target: { value: 'Wait for me.' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Reply and hold' }))
    await waitFor(() =>
      expect(endpoints.replyTicket).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'Wait for me.',
        true,
      ),
    )
    await waitFor(() => expect(screen.getByLabelText('Reply')).toHaveValue(''))
  })

  it('keeps the reply draft across Activity views', async () => {
    renderAt('/tickets/acme/T-3/conversation')
    fireEvent.change(await screen.findByLabelText('Reply'), {
      target: { value: 'Half a thought' },
    })
    fireEvent.click(screen.getByRole('radio', { name: /^Trajectory/ }))
    await waitFor(() =>
      expect(screen.queryByLabelText('Reply')).not.toBeInTheDocument(),
    )
    fireEvent.click(screen.getByRole('radio', { name: /^Conversation/ }))
    expect(await screen.findByLabelText('Reply')).toHaveValue('Half a thought')
  })

  it('keeps text typed while a reply is being sent', async () => {
    let finish: (task: typeof BLOCKED) => void = () => undefined
    vi.mocked(endpoints.replyTicket).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    renderAt('/tickets/acme/T-3/conversation')
    const box = await screen.findByLabelText('Reply')
    fireEvent.change(box, { target: { value: 'First.' } })
    fireEvent.keyDown(box, { key: 'Enter' })
    await waitFor(() =>
      expect(endpoints.replyTicket).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'First.',
        false,
      ),
    )
    fireEvent.change(box, { target: { value: 'Second.' } })
    finish(BLOCKED)
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Send reply' })).toBeEnabled(),
    )
    expect(screen.getByLabelText('Reply')).toHaveValue('Second.')
  })

  it.each(['conversation', 'input'])(
    'shows a skeleton, not an empty state, while the log loads (%s)',
    async (tab) => {
      vi.mocked(endpoints.listTicketEvents).mockReturnValue(
        new Promise(() => {}),
      )
      renderAt(`/tickets/acme/T-3/${tab}`)
      expect(
        await screen.findByRole('status', { name: 'Loading the task log' }),
      ).toHaveAttribute('aria-busy', 'true')
      expect(
        screen.queryByText('This ticket has not asked for input.'),
      ).not.toBeInTheDocument()
    },
  )

  it('keeps a pending reply pending across Activity views', async () => {
    let finish: (task: typeof BLOCKED) => void = () => undefined
    vi.mocked(endpoints.replyTicket).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    renderAt('/tickets/acme/T-3/conversation')
    const box = await screen.findByLabelText('Reply')
    fireEvent.change(box, { target: { value: 'Only once.' } })
    fireEvent.keyDown(box, { key: 'Enter' })
    await waitFor(() => expect(endpoints.replyTicket).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByRole('radio', { name: /^Trajectory/ }))
    await waitFor(() =>
      expect(screen.queryByLabelText('Reply')).not.toBeInTheDocument(),
    )
    fireEvent.click(screen.getByRole('radio', { name: /^Conversation/ }))
    const again = await screen.findByLabelText('Reply')
    expect(again).toHaveValue('Only once.')
    expect(screen.getByRole('button', { name: 'Send reply' })).toBeDisabled()
    expect(
      screen.getByRole('button', { name: 'Reply and hold' }),
    ).toBeDisabled()
    fireEvent.keyDown(again, { key: 'Enter' })
    expect(endpoints.replyTicket).toHaveBeenCalledTimes(1)
    finish(BLOCKED)
    await waitFor(() => expect(screen.getByLabelText('Reply')).toHaveValue(''))
    fireEvent.change(screen.getByLabelText('Reply'), {
      target: { value: 'Next.' },
    })
    expect(screen.getByRole('button', { name: 'Send reply' })).toBeEnabled()
  })

  it('sends a reply on Enter and keeps Shift+Enter for a new line', async () => {
    vi.mocked(endpoints.replyTicket).mockResolvedValue(BLOCKED)
    renderAt('/tickets/acme/T-3/conversation')
    const box = await screen.findByLabelText('Reply')
    fireEvent.change(box, { target: { value: 'Use the staging cluster.' } })
    fireEvent.keyDown(box, { key: 'Enter', shiftKey: true })
    expect(endpoints.replyTicket).not.toHaveBeenCalled()
    fireEvent.keyDown(box, { key: 'Enter' })
    await waitFor(() =>
      expect(endpoints.replyTicket).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'Use the staging cluster.',
        false,
      ),
    )
    await waitFor(() => expect(screen.getByLabelText('Reply')).toHaveValue(''))
  })

  it('keeps Enter as a new line after a touch on the reply box', async () => {
    vi.mocked(endpoints.replyTicket).mockResolvedValue(BLOCKED)
    renderAt('/tickets/acme/T-3/conversation')
    const box = await screen.findByLabelText('Reply')
    fireEvent.change(box, { target: { value: 'From a tablet.' } })
    fireEvent.pointerDown(box, { pointerType: 'touch' })
    fireEvent.keyDown(box, { key: 'Enter' })
    expect(endpoints.replyTicket).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('radio', { name: /^Trajectory/ }))
    await waitFor(() =>
      expect(screen.queryByLabelText('Reply')).not.toBeInTheDocument(),
    )
    fireEvent.click(screen.getByRole('radio', { name: /^Conversation/ }))
    const again = await screen.findByLabelText('Reply')
    fireEvent.keyDown(again, { key: 'Enter' })
    expect(endpoints.replyTicket).not.toHaveBeenCalled()
    fireEvent.pointerDown(again, { pointerType: 'mouse' })
    fireEvent.keyDown(again, { key: 'Enter' })
    await waitFor(() =>
      expect(endpoints.replyTicket).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'From a tablet.',
        false,
      ),
    )
  })

  it('sends on Enter after a mouse press on a coarse pointer', async () => {
    vi.mocked(endpoints.replyTicket).mockResolvedValue(BLOCKED)
    const fine = window.matchMedia
    vi.stubGlobal('matchMedia', (query: string) => ({
      ...fine(query),
      matches: query === '(pointer: coarse)',
    }))
    renderAt('/tickets/acme/T-3/conversation')
    const box = await screen.findByLabelText('Reply')
    fireEvent.change(box, { target: { value: 'With a mouse.' } })
    fireEvent.keyDown(box, { key: 'Enter' })
    expect(endpoints.replyTicket).not.toHaveBeenCalled()
    fireEvent.pointerDown(box, { pointerType: 'mouse' })
    fireEvent.keyDown(box, { key: 'Enter' })
    await waitFor(() =>
      expect(endpoints.replyTicket).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'With a mouse.',
        false,
      ),
    )
    vi.unstubAllGlobals()
  })

  it('does not send an empty reply', async () => {
    renderAt('/tickets/acme/T-3/conversation')
    const box = await screen.findByLabelText('Reply')
    expect(screen.getByRole('button', { name: 'Send reply' })).toBeDisabled()
    fireEvent.keyDown(box, { key: 'Enter' })
    expect(endpoints.replyTicket).not.toHaveBeenCalled()
  })

  it(
    'appends new events by seq without a reload (O4)',
    async () => {
      renderAt('/tickets/acme/T-3/conversation')
      await screen.findByText('I read the task.')
      LOG.push(event(4, 'turn', { body: 'A new turn.' }))
      try {
        expect(
          await screen.findByText(
            'A new turn.',
            {},
            { timeout: EVENT_POLL_MS + 2000 },
          ),
        ).toBeInTheDocument()
      } finally {
        LOG.pop()
      }
      expect(screen.getByText('I read the task.')).toBeInTheDocument()
      expect(endpoints.listTicketEvents).toHaveBeenCalledWith(
        'acme',
        'T-3',
        3,
        expect.any(Number),
        expect.anything(),
      )
    },
    EVENT_POLL_MS + 5000,
  )

  it('runs an agent from its detail page', async () => {
    vi.mocked(endpoints.resolvePrompt).mockResolvedValue({
      label: 'stable',
      ref: 'agents/mender@stable',
      version: promptVersion(),
    })
    vi.mocked(endpoints.getAgentToolCatalog).mockResolvedValue(catalog())
    vi.mocked(endpoints.createTicket).mockResolvedValue(
      task({ short_id: 'T-9' }),
    )
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      {
        archived: false,
        id: 'p-1',
        project_types: [{ name: 'HTTP API' }],
        slug: 'billing',
      },
    ] as Awaited<ReturnType<typeof endpoints.getProjectsSlim>>)
    renderAt('/agents/manage/mender')
    fireEvent.click(await screen.findByRole('button', { name: 'Run' }))
    const dialog = screen.getByRole('dialog')
    fireEvent.change(within(dialog).getByLabelText(/Describe the work/), {
      target: { value: 'Check the build\nFind why it fails.' },
    })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Projects' }))
    fireEvent.click(await screen.findByRole('option', { name: /billing/ }))
    fireEvent.keyDown(screen.getByPlaceholderText('Search projects'), {
      key: 'Escape',
    })
    fireEvent.click(
      within(dialog).getByRole('button', { name: 'Create ticket' }),
    )
    await waitFor(() =>
      expect(endpoints.createTicket).toHaveBeenCalledWith('acme', {
        agent_slug: 'mender',
        assignee_kind: 'agent',
        custom_fields: {},
        description: 'Check the build\nFind why it fails.',
        due_date: null,
        initiative: null,
        labels: [],
        priority: 'normal',
        project_ids: ['p-1'],
        requires: [],
        roles: {},
        team: null,
        title: 'Check the build',
        type: 'task',
      }),
    )
    await waitFor(() =>
      expect(window.location.pathname).toBe('/tickets/acme/T-9/overview'),
    )
  })

  describe('grouped by workflow run', () => {
    const at = (minute: number) =>
      `2026-10-08T12:${String(minute).padStart(2, '0')}:00Z`
    const RUN = unitRow(
      task({
        id: 'run-rep',
        short_id: 'T-23',
        status: 'running',
        title: 'Merge check PSE-1',
      }),
      [
        unitItem({
          closed_at: at(5),
          created_at: at(1),
          node_key: 'implement',
          outcome: 'done_acted',
          short_id: 'T-21',
          status: 'closed',
          title: 'Implement PSE-1',
        }),
        ...[25, 26, 27].map((n) =>
          unitItem({
            created_at: at(n - 23),
            nested: true,
            parent_short_id: 'T-21',
            short_id: `T-${n}`,
            status: 'closed',
            title: `Run check ${n}`,
          }),
        ),
        unitItem({
          closed_at: at(8),
          created_at: at(6),
          node_key: 'review',
          outcome: 'done_nothing_to_act_on',
          short_id: 'T-22',
          status: 'closed',
          title: 'Review PSE-1',
        }),
        unitItem({
          created_at: at(7),
          nested: true,
          parent_short_id: 'T-22',
          short_id: 'T-24',
          status: 'closed',
          title: 'Run tests for T-22',
        }),
        unitItem({
          created_at: at(9),
          node_key: 'merge-check',
          short_id: 'T-23',
          status: 'running',
          title: 'Merge check PSE-1',
        }),
      ],
      {
        key: 'run:run-1',
        run_id: 'run-1',
        subject: 'PSE-1',
        workflow_name: 'Ticket implementation',
        workflow_slug: 'impl',
      },
    )
    const SOLO = unitRow(
      task({ id: 'solo', short_id: 'T-30', title: 'Solo work' }),
      [unitItem({ short_id: 'T-30', title: 'Solo work' })],
    )

    // jsdom has no scrollIntoView.
    const scrollIntoView = vi.fn()
    beforeEach(() => {
      scrollIntoView.mockClear()
      Element.prototype.scrollIntoView = scrollIntoView
    })
    afterEach(() => {
      Reflect.deleteProperty(Element.prototype, 'scrollIntoView')
    })

    beforeEach(() => {
      const countAll = vi.mocked(endpoints.countTickets).getMockImplementation()
      const listAll = vi.mocked(endpoints.listTickets).getMockImplementation()
      vi.mocked(endpoints.countTickets).mockImplementation(
        async (org, params, signal) =>
          params.group_by === 'run'
            ? {
                closed: 0,
                input: 0,
                paused: 0,
                queued: 1,
                running: 1,
                tickets: 8,
              }
            : countAll!(org, params, signal),
      )
      vi.mocked(endpoints.listTickets).mockImplementation(
        async (org, params, signal) => {
          if (params.group_by !== 'run') return listAll!(org, params, signal)
          if (params.group === 'running') return [RUN]
          return params.group === 'queued' ? [SOLO] : []
        },
      )
    })

    const groupByRun = async (path = '/tickets') => {
      renderAt(path)
      await screen.findByText('Busy')
      fireEvent.click(
        screen.getByRole('button', { name: 'Group by workflow run' }),
      )
      return screen.findByRole('button', { name: 'Expand PSE-1' })
    }

    it('asks for the tickets of swarm runs only when switched on', async () => {
      renderAt('/tickets')
      await screen.findByText('Busy')
      expect(endpoints.countTickets).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ swarm_runs: undefined }),
        expect.anything(),
      )
      const toggle = screen.getByRole('button', { name: 'Show swarm runs' })
      fireEvent.click(toggle)
      expect(toggle).toHaveAttribute('aria-pressed', 'true')
      await waitFor(() =>
        expect(endpoints.countTickets).toHaveBeenCalledWith(
          'acme',
          expect.objectContaining({ swarm_runs: true }),
          expect.anything(),
        ),
      )
    })

    it('switches the list to one row per run and back', async () => {
      await groupByRun()
      const toggle = screen.getByRole('button', {
        name: 'Group by workflow run',
      })
      expect(toggle).toHaveAttribute('aria-pressed', 'true')
      expect(endpoints.countTickets).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ group_by: 'run' }),
        expect.anything(),
      )
      expect(window.localStorage.setItem).toHaveBeenCalledWith(
        'imbi.tasks.byRun',
        'true',
      )
      expect(screen.getByText('2 rows for 8 tickets')).toBeInTheDocument()
      expect(screen.queryByText('Busy')).not.toBeInTheDocument()
      fireEvent.click(toggle)
      expect(await screen.findByText('Busy')).toBeInTheDocument()
      expect(toggle).toHaveAttribute('aria-pressed', 'false')
      expect(screen.getByText('4 tickets')).toBeInTheDocument()
    })

    it('shows a run as one row with its counts and a bar per ticket', async () => {
      const expand = await groupByRun()
      const row = expand.parentElement!
      expect(within(row).getByText('Ticket implementation')).toBeVisible()
      expect(within(row).getByText('3 tasks · +4 child')).toBeVisible()
      const bars = [...row.querySelectorAll<HTMLElement>('[data-bar]')]
      expect(bars.map((b) => b.dataset.bar)).toEqual(['T-21', 'T-22', 'T-23'])
      expect(bars[0]).toHaveClass('bg-(--ds-border-success)')
      expect(bars[1]).toHaveClass('bg-(--ds-border-success)/40')
      expect(bars[2]).toHaveClass('bg-(--ds-border-info)')
      expect(within(row).getByRole('link')).toHaveAttribute(
        'href',
        '/tickets/acme/T-23?group=run',
      )
    })

    it('expands a run to its tickets and their children', async () => {
      const expand = await groupByRun()
      expect(screen.queryByText('Implement PSE-1')).not.toBeInTheDocument()
      fireEvent.click(expand)
      expect(expand).toHaveAttribute('aria-expanded', 'true')
      const list = screen.getByRole('list', { name: 'Tickets of PSE-1' })
      const shown = () =>
        within(list)
          .getAllByRole('link')
          .map((a) => a.getAttribute('href'))
      // The last two children of T-21 show until Show all.
      expect(shown()).toEqual([
        '/tickets/acme/T-21?group=run',
        '/tickets/acme/T-26?group=run',
        '/tickets/acme/T-27?group=run',
        '/tickets/acme/T-22?group=run',
        '/tickets/acme/T-24?group=run',
        '/tickets/acme/T-23?group=run',
        '/agents/workflows/impl/runs/run-1',
      ])
      fireEvent.click(
        within(list).getByRole('button', { name: 'Show all 3 child tasks' }),
      )
      expect(shown()).toContain('/tickets/acme/T-25?group=run')
      expect(within(list).getByText('Open run')).toBeInTheDocument()
      fireEvent.click(expand)
      expect(
        screen.queryByRole('list', { name: 'Tickets of PSE-1' }),
      ).not.toBeInTheDocument()
    })

    it('marks the selected ticket inside an expanded run', async () => {
      const expand = await groupByRun('/tickets/acme/T-24')
      fireEvent.click(expand)
      const list = screen.getByRole('list', { name: 'Tickets of PSE-1' })
      expect(
        within(list)
          .getAllByRole('link')
          .find((a) => a.getAttribute('aria-current') === 'page'),
      ).toHaveAttribute('href', '/tickets/acme/T-24?group=run')
    })

    it('opens the run that holds the ticket it reveals', async () => {
      vi.mocked(endpoints.getTicketPosition).mockResolvedValue({
        group: 'running',
        index: 0,
      })
      await groupByRun('/tickets/acme/T-24')
      fireEvent.click(screen.getByRole('button', { name: 'Reveal in list' }))
      expect(
        await screen.findByRole('list', { name: 'Tickets of PSE-1' }),
      ).toBeInTheDocument()
      expect(endpoints.getTicketPosition).toHaveBeenLastCalledWith(
        'acme',
        'T-24',
        expect.objectContaining({ group_by: 'run' }),
      )
      // Then the ticket's own row comes into view, not only the unit.
      await waitFor(() =>
        expect(
          scrollIntoView.mock.contexts.map((el) =>
            (el as HTMLElement).getAttribute('href'),
          ),
        ).toContain('/tickets/acme/T-24?group=run'),
      )
    })

    it('fetches the page of a collapsed group to open the revealed run', async () => {
      // A new browser tab groups as the user did the last time.
      window.sessionStorage.removeItem('imbi.tickets.filters')
      vi.mocked(window.localStorage.getItem).mockImplementation((key) =>
        key === 'imbi.tasks.collapsed'
          ? '["running"]'
          : key === 'imbi.tasks.byRun'
            ? 'true'
            : null,
      )
      vi.mocked(endpoints.getTicketPosition).mockResolvedValue({
        group: 'running',
        index: 0,
      })
      try {
        renderAt('/tickets/acme/T-24')
        expect(
          await screen.findByRole('list', { name: 'Tickets of PSE-1' }),
        ).toBeInTheDocument()
      } finally {
        vi.mocked(window.localStorage.getItem).mockReturnValue(null)
      }
    })

    it('opens a truncated run whose items miss its own row ticket', async () => {
      const listRun = vi.mocked(endpoints.listTickets).getMockImplementation()
      vi.mocked(endpoints.listTickets).mockImplementation(
        async (org, params, signal) =>
          params.group_by === 'run' && params.group === 'running'
            ? [
                {
                  ...RUN,
                  unit: {
                    ...RUN.unit!,
                    items: RUN.unit!.items.filter((i) => i.short_id !== 'T-23'),
                    tickets: 101,
                    truncated: true,
                  },
                },
              ]
            : listRun!(org, params, signal),
      )
      vi.mocked(endpoints.getTicketPosition).mockResolvedValue({
        group: 'running',
        index: 0,
      })
      const spy = layout({
        content: (el) =>
          parseFloat(
            el.querySelector<HTMLElement>(':scope > .relative')?.style.height ??
              '0',
          ),
        isPane: (el) =>
          el.classList.contains('overflow-y-auto') &&
          el.querySelector(':scope > .relative') !== null,
        pane: 600,
        row: (el) => (el.querySelector('h3') ? 29 : 72),
      })
      try {
        await groupByRun('/tickets/acme/T-23')
        // The row is in view, but T-23 shows only in the open unit.
        const reveal = screen.getByRole('button', { name: 'Reveal in list' })
        await waitFor(() => expect(reveal).toBeEnabled())
        fireEvent.click(reveal)
        const list = await screen.findByRole('list', {
          name: 'Tickets of PSE-1',
        })
        expect(
          within(list).getByText('Showing the first 6 of 101 tickets.'),
        ).toBeInTheDocument()
      } finally {
        spy.mockRestore()
      }
    })

    it('opens a truncated run whose items miss the revealed ticket', async () => {
      const listRun = vi.mocked(endpoints.listTickets).getMockImplementation()
      vi.mocked(endpoints.listTickets).mockImplementation(
        async (org, params, signal) =>
          params.group_by === 'run' && params.group === 'running'
            ? [
                {
                  ...RUN,
                  unit: { ...RUN.unit!, tickets: 101, truncated: true },
                },
              ]
            : listRun!(org, params, signal),
      )
      vi.mocked(endpoints.getTicketPosition).mockResolvedValue({
        group: 'running',
        index: 0,
      })
      await groupByRun('/tickets/acme/T-99')
      fireEvent.click(screen.getByRole('button', { name: 'Reveal in list' }))
      const list = await screen.findByRole('list', {
        name: 'Tickets of PSE-1',
      })
      expect(
        within(list).getByText('Showing the first 7 of 101 tickets.'),
      ).toBeInTheDocument()
    })

    it('shows the selected child that Show all would hide', async () => {
      fireEvent.click(await groupByRun('/tickets/acme/T-25'))
      const list = screen.getByRole('list', { name: 'Tickets of PSE-1' })
      const link = within(list)
        .getAllByRole('link')
        .find((a) => a.getAttribute('href') === '/tickets/acme/T-25?group=run')
      expect(link).toHaveAttribute('aria-current', 'page')
    })

    it('shows a child whose parent the truncated items leave out', async () => {
      const ORPHAN = unitRow(
        task({ id: 'orphan', short_id: 'T-91', title: 'Top ticket' }),
        [
          unitItem({ short_id: 'T-91', title: 'Top ticket' }),
          unitItem({
            created_at: '2026-10-08T12:01:00Z',
            nested: true,
            parent_short_id: 'T-90',
            short_id: 'T-92',
            title: 'Child of a cut parent',
          }),
        ],
        { subject: 'PSE-9', tickets: 150, truncated: true },
      )
      const listRun = vi.mocked(endpoints.listTickets).getMockImplementation()
      vi.mocked(endpoints.listTickets).mockImplementation(
        async (org, params, signal) =>
          params.group_by === 'run' && params.group === 'queued'
            ? [ORPHAN]
            : listRun!(org, params, signal),
      )
      await groupByRun()
      const expand = await screen.findByRole('button', {
        name: 'Expand PSE-9',
      })
      const bars = [
        ...expand.parentElement!.querySelectorAll<HTMLElement>('[data-bar]'),
      ]
      expect(bars.map((b) => b.dataset.bar)).toEqual(['T-91', 'T-92'])
      fireEvent.click(expand)
      expect(
        within(
          screen.getByRole('list', { name: 'Tickets of PSE-9' }),
        ).getByText('Child of a cut parent'),
      ).toBeInTheDocument()
    })

    it('shows a run of one ticket as a ticket row', async () => {
      await groupByRun()
      await waitFor(() => expect(inboxTitles()).toEqual(['PSE-1', 'Solo work']))
      expect(
        screen.queryByRole('button', { name: /Expand Solo work/ }),
      ).not.toBeInTheDocument()
    })
  })
})
