import { Route, Routes } from 'react-router-dom'

import { toast } from 'sonner'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { SwarmsManagement } from '../SwarmsManagement'
import type { ProjectRun, Swarm, SwarmRun } from '../types'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  controlSwarmProjectRun: vi.fn(),
  controlSwarmRun: vi.fn(),
  getProjectsSlim: vi.fn(),
  getSwarm: vi.fn(),
  getSwarmRun: vi.fn(),
  getSwarmVersion: vi.fn(),
  listAgents: vi.fn(),
  listProjectTypes: vi.fn(),
  listSwarmProjectRuns: vi.fn(),
  listSwarmRuns: vi.fn(),
  listSwarmRunSelections: vi.fn(),
  listSwarms: vi.fn(),
  listSwarmVersions: vi.fn(),
  startSwarmRun: vi.fn(),
}))

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({
    selectedOrganization: {
      slug: 'acme',
      swarm: { max_concurrent_project_runs: 8, max_cost_per_run: '50' },
    },
  }),
}))

const auth = vi.hoisted(() => ({
  user: {
    is_admin: false,
    organizations: [
      {
        organization_slug: 'acme',
        permissions: ['agent:read', 'swarm:read', 'swarm:run'],
      },
    ],
    permissions: [] as string[],
  },
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }))

const SWARM: Swarm = {
  active_version: 2,
  agent_id: 'agent-1',
  created_at: '2026-11-30T00:00:00Z',
  created_by: 'a@example.com',
  description: 'Moves projects to Python 3.12',
  draft_version: null,
  id: '00000000-0000-0000-0000-000000000001',
  name: 'Python 3.12 upgrade',
  origin: 'imbi',
  owner_team: { id: 't', name: 'Platform', slug: 'platform' },
  slug: 'python-312',
  updated_at: '2026-11-30T00:00:00Z',
}

const RUN: SwarmRun = {
  accountable: 'a@example.com',
  cost: '12.5',
  cost_limit: '50',
  counts: { active: 1, failed: 2, succeeded: 3 },
  created_at: '2026-12-01T00:00:00Z',
  ended_at: null,
  id: 'run-1',
  options: { concurrency: 5, dry_run: false },
  planner_ticket_id: '00000000-0000-0000-0000-000000000007',
  planner_ticket_short_id: 'T-7',
  reason: null,
  selection_done_at: '2026-12-01T00:01:00Z',
  started_by: 'a@example.com',
  state: 'running',
  target: { all_projects: true },
  updated_at: '2026-12-01T00:01:00Z',
  version: 2,
}

function projectRun(over: Partial<ProjectRun>): ProjectRun {
  return {
    attempt: 1,
    branch_heads: {},
    cost_total: '1.5',
    created_at: '2026-12-01T00:00:00Z',
    ended_at: '2026-12-01T00:02:00Z',
    external_write_at: null,
    external_writes: [],
    id: 'pr-1',
    mode: 'run',
    outcome: null,
    outcome_reason: null,
    project_id: 'p1',
    project_slug: 'billing-api',
    result: null,
    resume_from: null,
    short_id: 'T-42',
    state: 'succeeded',
    ticket_status: 'closed',
    workspace: null,
    ...over,
  }
}

function renderAt(path: string) {
  window.history.pushState({}, '', path)
  return render(
    <Routes>
      <Route
        element={<SwarmsManagement />}
        path="/agents/:section?/:slug?/:action?/:tab?/:item?"
      />
    </Routes>,
  )
}

describe('SwarmsManagement', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.listSwarms).mockResolvedValue([SWARM])
    vi.mocked(endpoints.getSwarm).mockResolvedValue(SWARM)
    vi.mocked(endpoints.listAgents).mockResolvedValue([])
    vi.mocked(endpoints.listProjectTypes).mockResolvedValue([])
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([])
    vi.mocked(endpoints.listSwarmRuns).mockResolvedValue([RUN])
    vi.mocked(endpoints.getSwarmRun).mockResolvedValue(RUN)
    vi.mocked(endpoints.listSwarmRunSelections).mockResolvedValue([])
    vi.mocked(endpoints.getSwarmVersion).mockResolvedValue({
      activated_at: null,
      activated_by: null,
      created_at: '',
      created_by: '',
      definition: {
        actions: [{ type: 'shell' }],
        github: { create_pull_request: false },
      },
      files: [],
      pushes_default_branch: true,
      size: 0,
      source_commit_sha: null,
      source_path: null,
      source_tree_sha: null,
      state: 'active',
      updated_at: '',
      version: 2,
    })
    vi.mocked(endpoints.listSwarmProjectRuns).mockResolvedValue([
      projectRun({
        result: {
          pull_request_number: 1,
          pull_request_url: 'https://github.com/o/r/pull/1',
        },
      }),
      projectRun({
        id: 'pr-2',
        project_id: 'p2',
        project_slug: 'mailer',
        state: 'failed',
      }),
    ])
  })

  it('lists swarms with their state and a removed agent', async () => {
    renderAt('/agents/swarms')
    const row = (await screen.findByText('Python 3.12 upgrade')).closest('tr')!
    expect(row).toHaveTextContent('Active v2')
    expect(row).toHaveTextContent('Platform')
    await waitFor(() => expect(row).toHaveTextContent('Agent removed'))
  })

  it('filters swarms by state and sorts them by name', async () => {
    vi.mocked(endpoints.listSwarms).mockResolvedValue([
      SWARM,
      {
        ...SWARM,
        active_version: null,
        draft_version: 1,
        name: 'Add a linter',
        slug: 'linter',
      },
    ])
    renderAt('/agents/swarms')
    await screen.findByText('Python 3.12 upgrade')
    const names = () =>
      screen
        .getAllByRole('row')
        .slice(1)
        .map((r) => r.textContent)
    expect(names()[0]).toContain('Add a linter')
    fireEvent.click(screen.getByRole('button', { name: 'Name' }))
    expect(names()[0]).toContain('Python 3.12 upgrade')
    fireEvent.click(screen.getByRole('radio', { name: /^Draft/ }))
    expect(names()).toHaveLength(1)
    expect(names()[0]).toContain('Add a linter')
  })

  it('narrows the rows by the Owner team header filter', async () => {
    vi.mocked(endpoints.listSwarms).mockResolvedValue([
      SWARM,
      {
        ...SWARM,
        name: 'Add a linter',
        owner_team: { id: 'u', name: 'Web', slug: 'web' },
        slug: 'linter',
      },
    ])
    renderAt('/agents/swarms')
    await screen.findByText('Add a linter')
    fireEvent.click(
      screen.getByRole('button', { name: 'Filter by Owner team' }),
    )
    fireEvent.click(within(await screen.findByRole('dialog')).getByText('Web'))
    await waitFor(() =>
      expect(screen.queryByText('Python 3.12 upgrade')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Add a linter')).toBeInTheDocument()
  })

  it('narrows the rows by the Agent header filter', async () => {
    vi.mocked(endpoints.listAgents).mockResolvedValue([
      { id: 'agent-2', name: 'Linter bot' },
    ] as Awaited<ReturnType<typeof endpoints.listAgents>>)
    vi.mocked(endpoints.listSwarms).mockResolvedValue([
      SWARM,
      { ...SWARM, agent_id: 'agent-2', name: 'Add a linter', slug: 'linter' },
    ])
    renderAt('/agents/swarms')
    await screen.findByText('Linter bot')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Agent' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Linter bot'),
    )
    await waitFor(() =>
      expect(screen.queryByText('Python 3.12 upgrade')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Add a linter')).toBeInTheDocument()
  })

  it('narrows the rows by the State header filter', async () => {
    vi.mocked(endpoints.listSwarms).mockResolvedValue([
      SWARM,
      {
        ...SWARM,
        active_version: null,
        draft_version: 1,
        name: 'Add a linter',
        slug: 'linter',
      },
    ])
    renderAt('/agents/swarms')
    await screen.findByText('Add a linter')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by State' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Draft'),
    )
    await waitFor(() =>
      expect(screen.queryByText('Python 3.12 upgrade')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Add a linter')).toBeInTheDocument()
  })

  it('hides a column from the column picker and remembers it', async () => {
    renderAt('/agents/swarms')
    await screen.findByText('Python 3.12 upgrade')
    expect(
      screen.getByRole('columnheader', { name: /Agent/ }),
    ).toBeInTheDocument()
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Agent' }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('columnheader', { name: /Agent/ }),
      ).not.toBeInTheDocument(),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.swarms',
      '["agent"]',
    )
  })

  it('puts the list in the zone shell', async () => {
    renderAt('/agents/swarms')
    await screen.findByText('Python 3.12 upgrade')
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent(
      'Swarms',
    )
    expect(document.title).toBe('Imbi ⸱ Swarms')
  })

  it('confirms a push to the default branch on all projects', async () => {
    vi.mocked(endpoints.startSwarmRun).mockResolvedValue(RUN)
    renderAt('/agents/swarms')
    const row = (await screen.findByText('Python 3.12 upgrade')).closest('tr')!
    fireEvent.click(within(row).getByRole('button', { name: 'Run' }))

    expect(await screen.findByText('Runs shell commands')).toBeInTheDocument()
    expect(screen.getByText('Organization maximum: 8')).toBeInTheDocument()
    // No project is picked yet.
    expect(
      screen.getByRole('button', { name: 'Select projects' }),
    ).toBeDisabled()

    fireEvent.click(screen.getByRole('radio', { name: 'All projects' }))
    fireEvent.click(
      screen.getByRole('button', { name: 'Start for all projects' }),
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Start' }))

    await waitFor(() =>
      expect(endpoints.startSwarmRun).toHaveBeenCalledWith(
        'acme',
        'python-312',
        expect.objectContaining({
          target: { all_projects: true },
          version: 2,
        }),
      ),
    )
    await waitFor(() =>
      expect(window.location.pathname).toBe(
        '/agents/swarms/python-312/runs/run-1',
      ),
    )
  })

  it('starts the draft revision it showed, and refuses a changed draft', async () => {
    const draft = { ...SWARM, active_version: null, draft_version: 3 }
    vi.mocked(endpoints.listSwarms).mockResolvedValue([draft])
    vi.mocked(endpoints.getSwarmVersion).mockResolvedValue({
      ...(await endpoints.getSwarmVersion('acme', 'python-312', 2)),
      state: 'draft',
      updated_at: '2026-12-02T00:00:00Z',
      version: 3,
    })
    vi.mocked(endpoints.startSwarmRun).mockRejectedValue(
      new ApiError(409, 'Conflict', {
        detail: { error: 'draft_changed', message: 'changed' },
      }),
    )
    renderAt('/agents/swarms')
    const row = (await screen.findByText('Python 3.12 upgrade')).closest('tr')!
    fireEvent.click(within(row).getByRole('button', { name: 'Run' }))
    await screen.findByText('Runs shell commands')
    const loads = vi.mocked(endpoints.getSwarmVersion).mock.calls.length

    fireEvent.click(screen.getByRole('radio', { name: 'All projects' }))
    fireEvent.click(
      screen.getByRole('button', { name: 'Start for all projects' }),
    )

    await waitFor(() =>
      expect(endpoints.startSwarmRun).toHaveBeenCalledWith(
        'acme',
        'python-312',
        expect.objectContaining({
          updated_at: '2026-12-02T00:00:00Z',
          version: 3,
        }),
      ),
    )
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'The draft changed. Review it again.',
      ),
    )
    // The dialog reads the draft again.
    await waitFor(() =>
      expect(
        vi.mocked(endpoints.getSwarmVersion).mock.calls.length,
      ).toBeGreaterThan(loads),
    )
  })

  it('shows a run with tiles, a tile filter, and retry', async () => {
    vi.mocked(endpoints.controlSwarmRun).mockResolvedValue(RUN)
    renderAt('/agents/swarms/python-312/runs/run-1')

    expect(await screen.findByText('Pull request opened')).toBeInTheDocument()
    expect(screen.getByText('mailer')).toBeInTheDocument()
    expect(screen.getByText('$12.50')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /^Failed/ }))
    expect(screen.queryByText('billing-api')).not.toBeInTheDocument()
    expect(screen.getByText('mailer')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Retry failed' }))
    expect(
      await screen.findByText(/Starts a new attempt for 2 failed projects/),
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() =>
      expect(endpoints.controlSwarmRun).toHaveBeenCalledWith(
        'acme',
        'python-312',
        'run-1',
        'retry-failed',
      ),
    )
  })

  it('links a run to its planner ticket', async () => {
    renderAt('/agents/swarms/python-312/runs/run-1')
    expect(
      await screen.findByRole('link', { name: 'Planner ticket T-7' }),
    ).toHaveAttribute('href', '/tickets/acme/T-7')
  })

  it('cancels a failed run while a project run still runs', async () => {
    vi.mocked(endpoints.getSwarmRun).mockResolvedValue({
      ...RUN,
      state: 'failed',
    })
    renderAt('/agents/swarms/python-312/runs/run-1')
    await screen.findByText('Pull request opened')
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument()
  })

  it('polls a failed run until its last project run ends', async () => {
    vi.mocked(endpoints.getSwarmRun)
      .mockResolvedValueOnce({ ...RUN, state: 'failed' })
      .mockResolvedValue({ ...RUN, counts: { failed: 2 }, state: 'failed' })
    renderAt('/agents/swarms/python-312/runs/run-1')
    await screen.findByRole('button', { name: 'Cancel' })
    await waitFor(
      () =>
        expect(
          screen.queryByRole('button', { name: 'Cancel' }),
        ).not.toBeInTheDocument(),
      { timeout: 5000 },
    )
  })

  it('hides Cancel on a failed run with nothing in progress', async () => {
    vi.mocked(endpoints.getSwarmRun).mockResolvedValue({
      ...RUN,
      counts: { failed: 2 },
      state: 'failed',
    })
    renderAt('/agents/swarms/python-312/runs/run-1')
    await screen.findByText('Pull request opened')
    expect(
      screen.queryByRole('button', { name: 'Cancel' }),
    ).not.toBeInTheDocument()
  })

  it('hides the run controls without swarm:run', async () => {
    auth.user.organizations[0].permissions = ['swarm:read']
    renderAt('/agents/swarms/python-312/runs/run-1')
    await screen.findByText('Pull request opened')
    expect(
      screen.queryByRole('button', { name: 'Pause' }),
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: 'Cancel' }),
    ).not.toBeInTheDocument()
    auth.user.organizations[0].permissions = [
      'agent:read',
      'swarm:read',
      'swarm:run',
    ]
  })

  it('shows a pull request URL that is not http(s) as text', async () => {
    vi.mocked(endpoints.listSwarmProjectRuns).mockResolvedValue([
      projectRun({ result: { pull_request_url: 'javascript:alert(1)' } }),
    ])
    renderAt('/agents/swarms/python-312/runs/run-1/pr-1')
    expect(await screen.findByText('javascript:alert(1)')).toBeInTheDocument()
    expect(
      screen.queryByRole('link', { name: 'javascript:alert(1)' }),
    ).not.toBeInTheDocument()
  })

  it('shows a project run with its ticket and pull request', async () => {
    renderAt('/agents/swarms/python-312/runs/run-1/pr-1')
    expect(
      await screen.findByRole('link', {
        name: 'https://github.com/o/r/pull/1',
      }),
    ).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Ticket T-42/ })).toHaveAttribute(
      'href',
      '/tickets/acme/T-42',
    )
  })

  it('resumes a failed project run from its kept workspace', async () => {
    vi.mocked(endpoints.controlSwarmProjectRun).mockResolvedValue(RUN)
    vi.mocked(endpoints.listSwarmProjectRuns).mockResolvedValue([
      projectRun({
        id: 'pr-2',
        state: 'failed',
        workspace: {
          branch_heads: {},
          created_at: '2026-12-01T00:00:00Z',
          engine_version: '2.70.0',
          expires_at: '2999-01-01T00:00:00Z',
          format: 1,
          resume: { action_name: 'upgrade', stage: 'primary' },
          sha256: 'x',
          size: 10,
          swarm_version: 2,
        },
      }),
    ])
    renderAt('/agents/swarms/python-312/runs/run-1/pr-2')
    expect(await screen.findByText('upgrade')).toBeInTheDocument()
    // The version has no followup action.
    expect(
      screen.queryByRole('button', { name: 'Re-run followup' }),
    ).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Resume' }))
    const dialog = await screen.findByRole('alertdialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Resume' }))
    await waitFor(() =>
      expect(endpoints.controlSwarmProjectRun).toHaveBeenCalledWith(
        'acme',
        'python-312',
        'run-1',
        'pr-2',
        'resume',
      ),
    )
  })

  it('re-runs the followup stage of a pull request', async () => {
    vi.mocked(endpoints.getSwarmVersion).mockResolvedValue({
      activated_at: null,
      activated_by: null,
      created_at: '',
      created_by: '',
      definition: { actions: [{ stage: 'followup', type: 'shell' }] },
      files: [],
      pushes_default_branch: false,
      size: 0,
      source_commit_sha: null,
      source_path: null,
      source_tree_sha: null,
      state: 'active',
      updated_at: '',
      version: 2,
    })
    renderAt('/agents/swarms/python-312/runs/run-1/pr-1')
    fireEvent.click(
      await screen.findByRole('button', { name: 'Re-run followup' }),
    )
    const dialog = await screen.findByRole('alertdialog')
    fireEvent.click(
      within(dialog).getByRole('button', { name: 'Re-run followup' }),
    )
    await waitFor(() =>
      expect(endpoints.controlSwarmProjectRun).toHaveBeenCalledWith(
        'acme',
        'python-312',
        'run-1',
        'pr-1',
        'rerun-followup',
      ),
    )
  })
})
