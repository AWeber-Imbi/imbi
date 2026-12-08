import { Route, Routes } from 'react-router-dom'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { ScheduledRun, ScheduledTask } from '@/types/scheduler'

const auth = vi.hoisted(() => ({
  user: { email: 'me@example.com', is_admin: true },
}))

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/scheduler', () => ({
  createScheduledTask: vi.fn(),
  getScheduledTask: vi.fn(),
  listScheduledTaskRuns: vi.fn(),
  listScheduledTasks: vi.fn(),
  pauseScheduledTask: vi.fn(),
  resumeScheduledTask: vi.fn(),
}))

const base = {
  created_at: '2026-11-13T00:00:00Z',
  created_by: 'imbi-scheduler',
  description: null,
  execution: {
    max_running_instances: 1,
    misfire_grace_time: 300,
    retries: 0,
    retry_backoff: 'exponential',
    timeout: 120,
  },
  identity: { kind: 'service_account', subject: 'imbi-scheduler' },
  last_run_at: null,
  next_run_at: '2026-11-13T18:00:00Z',
  timezone: 'UTC',
  updated_at: '2026-11-13T00:00:00Z',
  updated_by: null,
} as const

const tasks: ScheduledTask[] = [
  {
    ...base,
    enabled: true,
    id: '1',
    kind: 'system',
    name: 'Sync agent marketplaces',
    slug: 'marketplace-sync',
    target: {
      kind: 'api',
      method: 'POST',
      path: '/maintenance/operations/marketplace-sync/run',
    },
    trigger: { hours: 6, kind: 'interval' },
  },
  {
    ...base,
    enabled: false,
    id: '2',
    kind: 'user',
    name: 'Weekly scoring webhook',
    organization: 'acme',
    slug: 'weekly-scoring',
    target: { kind: 'gateway', payload: {}, webhook_id: 'nightly-scoring' },
    trigger: { expression: '0 2 * * 1-5', kind: 'cron' },
  },
]

const busyRun: ScheduledRun = {
  attempt: 1,
  duration_ms: 120,
  error_message: '',
  error_type: 'http_409',
  finished_at: '2026-11-13T14:00:01Z',
  fired_at: '2026-11-13T14:00:00Z',
  http_status: 409,
  response_excerpt: '{"detail":"Marketplace Sync is already running."}',
  run_id: 'r1',
  state: 'failed',
  task_slug: 'marketplace-sync',
}

// The scheduler returns the system job (no organization) only when the
// list asks for the tasks of no organization too.
async function mockLists() {
  const api = await import('@/api/scheduler')
  vi.mocked(api.listScheduledTasks).mockReset()
  vi.mocked(api.listScheduledTasks).mockImplementation(async (filter) =>
    filter.include_unscoped ? tasks : [tasks[1]],
  )
  return api
}

describe('ScheduledJobsManagement list', () => {
  beforeEach(() => {
    auth.user.is_admin = true
  })

  it('shows only the user jobs of the selected org to a non-admin', async () => {
    auth.user.is_admin = false
    const api = await mockLists()
    vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([])
    const { ScheduledJobsManagement } =
      await import('../ScheduledJobsManagement')
    render(<ScheduledJobsManagement />)

    await waitFor(() =>
      expect(screen.getByText('Weekly scoring webhook')).toBeInTheDocument(),
    )
    expect(api.listScheduledTasks).toHaveBeenCalledTimes(1)
    expect(api.listScheduledTasks).toHaveBeenCalledWith(
      { organization: 'acme' },
      expect.anything(),
    )
    expect(
      screen.queryByText('Sync agent marketplaces'),
    ).not.toBeInTheDocument()
  })

  it('starts without Calls and shows it from the column picker', async () => {
    const api = await mockLists()
    vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([])
    const { ScheduledJobsManagement } =
      await import('../ScheduledJobsManagement')
    render(<ScheduledJobsManagement />)
    await screen.findByText('Weekly scoring webhook')
    expect(
      screen.queryByRole('columnheader', { name: /Calls/ }),
    ).not.toBeInTheDocument()
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Calls' }),
    )
    expect(
      await screen.findByText('gateway → nightly-scoring'),
    ).toBeInTheDocument()
    expect(localStorage.setItem).toHaveBeenCalledWith('columns.schedules', '[]')
  })

  it.each([
    ['Kind', /^Custom/, 'Weekly scoring webhook', 'Sync agent marketplaces'],
    [
      'Schedule',
      /^Every 6 hours/,
      'Sync agent marketplaces',
      'Weekly scoring webhook',
    ],
    ['Method', /^POST/, 'Sync agent marketplaces', 'Weekly scoring webhook'],
    [
      'Last run',
      /^Paused/,
      'Weekly scoring webhook',
      'Sync agent marketplaces',
    ],
    ['On', /^Off/, 'Weekly scoring webhook', 'Sync agent marketplaces'],
  ])('filters by the %s header facet', async (label, option, kept, gone) => {
    // Show every column, Calls too.
    vi.mocked(localStorage.getItem).mockReturnValue('[]')
    const api = await mockLists()
    vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([])
    const { ScheduledJobsManagement } =
      await import('../ScheduledJobsManagement')
    render(<ScheduledJobsManagement />)
    await screen.findByText(gone)
    fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
    fireEvent.click(await screen.findByRole('checkbox', { name: option }))
    expect(screen.getByText(kept)).toBeInTheDocument()
    expect(screen.queryByText(gone)).not.toBeInTheDocument()
    vi.mocked(localStorage.getItem).mockReset()
  })

  it('renders jobs with schedule, system badge, and last state', async () => {
    const api = await mockLists()
    vi.mocked(api.listScheduledTaskRuns).mockImplementation(async (slug) =>
      slug === 'marketplace-sync' ? [busyRun] : [],
    )
    const { ScheduledJobsManagement } =
      await import('../ScheduledJobsManagement')
    render(<ScheduledJobsManagement />)

    await waitFor(() =>
      expect(screen.getByText('Sync agent marketplaces')).toBeInTheDocument(),
    )
    // A platform admin also gets the system jobs, which have no org.
    expect(api.listScheduledTasks).toHaveBeenCalledTimes(1)
    expect(api.listScheduledTasks).toHaveBeenCalledWith(
      { include_unscoped: true, organization: 'acme' },
      expect.anything(),
    )
    // A task slug is unique only per org: the run history names the org of
    // the job itself, '' for a system job, so an org job with the same slug
    // cannot shadow it.
    await waitFor(() =>
      expect(api.listScheduledTaskRuns).toHaveBeenCalledWith(
        'marketplace-sync',
        '',
        8,
        expect.anything(),
      ),
    )
    expect(api.listScheduledTaskRuns).toHaveBeenCalledWith(
      'weekly-scoring',
      'acme',
      8,
      expect.anything(),
    )
    expect(screen.getByText('system')).toBeInTheDocument()
    expect(screen.getByText('Every 6 hours')).toBeInTheDocument()
    expect(screen.getByText('Weekdays at 02:00')).toBeInTheDocument()
    await waitFor(() =>
      expect(screen.getAllByText('Already running').length).toBeGreaterThan(0),
    )
    // The paused job shows Paused in the next-run and last-run columns.
    expect(screen.getAllByText('Paused').length).toBeGreaterThan(0)

    const names = () =>
      screen
        .getAllByRole('row')
        .slice(1)
        .map((r) => r.textContent ?? '')
    fireEvent.click(screen.getByRole('button', { name: 'Job' }))
    expect(names()[0]).toContain('Sync agent marketplaces')
    fireEvent.click(screen.getByRole('button', { name: 'Job' }))
    expect(names()[0]).toContain('Weekly scoring webhook')
  })
})

describe('ScheduledJobsManagement detail', () => {
  // A system job and a job of the selected org with the same slug. The
  // scheduler gives the org job first unless the request asks for ''.
  const shared = [
    { ...tasks[0], name: 'System shared', slug: 'shared' },
    { ...tasks[1], name: 'Acme shared', slug: 'shared' },
  ]

  const mountAt = (path: string) => {
    window.history.pushState({}, '', path)
    return import('../ScheduledJobsManagement').then(
      ({ ScheduledJobsManagement }) =>
        render(
          <Routes>
            <Route
              element={<ScheduledJobsManagement />}
              path="/schedules/:slug/:action?"
            />
          </Routes>,
        ),
    )
  }

  beforeEach(async () => {
    const api = await mockLists()
    vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([])
    vi.mocked(api.getScheduledTask).mockReset()
    vi.mocked(api.getScheduledTask).mockImplementation(async (_slug, org) =>
      org === '' ? shared[0] : shared[1],
    )
  })

  it.each([
    [shared[0], 'System shared', 'Acme shared'],
    [shared[1], 'Acme shared', 'System shared'],
  ])('opens its own job: %#', async (job, shown, hidden) => {
    const api = await import('@/api/scheduler')
    const { jobKey } = await import('../scheduled-jobs/scheduledJobs')
    await mountAt(`/schedules/${encodeURIComponent(jobKey(job))}`)

    await waitFor(() => expect(screen.getByText(shown)).toBeInTheDocument())
    expect(screen.queryByText(hidden)).not.toBeInTheDocument()
    expect(api.getScheduledTask).toHaveBeenCalledWith(
      'shared',
      job.organization ?? '',
      expect.anything(),
    )
  })

  it('uses the selected org for an old link without one', async () => {
    const api = await import('@/api/scheduler')
    await mountAt('/schedules/shared')

    await waitFor(() =>
      expect(screen.getByText('Acme shared')).toBeInTheDocument(),
    )
    expect(api.getScheduledTask).toHaveBeenCalledWith(
      'shared',
      'acme',
      expect.anything(),
    )
  })
})

describe('ScheduledJobForm', () => {
  it('creates the job in the selected organization', async () => {
    const api = await import('@/api/scheduler')
    vi.mocked(api.createScheduledTask).mockResolvedValue(tasks[0])
    const { ScheduledJobForm } =
      await import('../scheduled-jobs/ScheduledJobForm')
    render(<ScheduledJobForm job={null} />)

    expect(screen.queryByText('Organization')).not.toBeInTheDocument()
    expect(
      screen.getByText('Relative to /organizations/acme in the Imbi API.'),
    ).toBeInTheDocument()
    fireEvent.change(screen.getByPlaceholderText('Nightly dependency audit'), {
      target: { value: 'Nightly audit' },
    })
    fireEvent.click(screen.getByRole('button', { name: /create job/i }))

    await waitFor(() => expect(api.createScheduledTask).toHaveBeenCalled())
    expect(vi.mocked(api.createScheduledTask).mock.calls[0][0]).toMatchObject({
      organization: 'acme',
      slug: 'nightly-audit',
    })
  })
})
