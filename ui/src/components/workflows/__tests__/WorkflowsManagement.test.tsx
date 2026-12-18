import { Route, Routes } from 'react-router-dom'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { recordSearch } from '@/lib/lastSearch'
import { act, fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { agent } from '../../agents/__tests__/fixtures'
import type { Workflow } from '../types'
import { WorkflowsManagement } from '../WorkflowsManagement'
import {
  CONDITION,
  node,
  orgRun,
  RUN,
  runCount,
  STEP_TYPES,
  stepType,
  workflow,
} from './fixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  activateWorkflow: vi.fn(),
  cancelWorkflowRun: vi.fn(),
  countWorkflowOrgRuns: vi.fn(),
  createPrompt: vi.fn(),
  createPromptVersion: vi.fn(),
  createWorkflow: vi.fn(),
  deleteWorkflow: vi.fn(),
  findSideEffectDeployments: vi.fn(),
  getWorkflow: vi.fn(),
  getWorkflowRun: vi.fn(),
  getWorkflowVersion: vi.fn(),
  listAgents: vi.fn(),
  listAIModels: vi.fn(),
  listStaleSideEffects: vi.fn(),
  listTeams: vi.fn(),
  listWorkflowOrgRuns: vi.fn(),
  listWorkflowRuns: vi.fn(),
  listWorkflows: vi.fn(),
  listWorkflowStepTypes: vi.fn(),
  listWorkflowVersions: vi.fn(),
  pauseWorkflow: vi.fn(),
  resolvePrompt: vi.fn(),
  resolveSideEffect: vi.fn(),
  retryWorkflowStep: vi.fn(),
  runPrompt: vi.fn(),
  startWorkflowRun: vi.fn(),
  starWorkflow: vi.fn(),
  testRunWorkflow: vi.fn(),
  unstarWorkflow: vi.fn(),
  updateWorkflow: vi.fn(),
  validateWorkflow: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const auth = vi.hoisted(() => ({
  user: {
    is_admin: true,
    organizations: [{ organization_slug: 'acme', permissions: [] }],
    permissions: [] as string[],
  } as {
    is_admin: boolean
    organizations: { organization_slug: string; permissions: string[] }[]
    permissions: string[]
    teams?: { organization_slug: string; team_slug: string }[]
  },
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }))

/** Opens a tab of the editor. Radix tabs open on mouse down. */
async function openTab(name: RegExp | string) {
  fireEvent.mouseDown(await screen.findByRole('tab', { name }), { button: 0 })
}

function renderAt(path: string) {
  window.history.pushState({}, '', path)
  return render(
    <Routes>
      <Route
        element={<WorkflowsManagement />}
        path="/agents/:section?/:slug?/:action?/:tab?"
      />
    </Routes>,
  )
}

function renderCaseWorkflow(
  labels: (null | string)[],
  edges: { port: number; source: string; target: string }[],
) {
  const base = workflow()
  const route = node({
    id: 'c',
    key: 'route',
    params: {
      cases: labels.map((label) => ({
        conditions: [{ a: 'x', b: 'y', operator: 'equals' }],
        label,
        match: 'all',
      })),
      mode: 'case',
    },
    position: { x: 320, y: 200 },
    title: 'Route',
    type: 'condition',
  })
  vi.mocked(endpoints.listWorkflowStepTypes).mockResolvedValue([
    ...STEP_TYPES,
    CONDITION,
  ])
  vi.mocked(endpoints.getWorkflow).mockResolvedValue(
    workflow({
      version: {
        ...base.version,
        graph: { edges, nodes: [...base.version.graph.nodes, route] },
      },
    }),
  )
  vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
  renderAt('/agents/workflows/deploy-guard')
}

async function savedBody() {
  await waitFor(() => expect(endpoints.updateWorkflow).toHaveBeenCalled())
  return vi.mocked(endpoints.updateWorkflow).mock.calls[0][2]
}

/** A user with workflow:write and no workflow:delete, in `team`. */
function writer(team: string) {
  const permissions = ['workflow:read', 'workflow:write']
  auth.user = {
    is_admin: false,
    organizations: [{ organization_slug: 'acme', permissions }],
    permissions,
    teams: [{ organization_slug: 'acme', team_slug: team }],
  }
}

describe('WorkflowsManagement', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    auth.user = {
      is_admin: true,
      organizations: [{ organization_slug: 'acme', permissions: [] }],
      permissions: [],
    }
    const { version: _version, ...summary } = workflow()
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      summary,
      {
        ...summary,
        description: 'Weekly sweep',
        name: 'Dependency sweep',
        slug: 'sweep',
        status: 'active',
      },
    ])
    vi.mocked(endpoints.listWorkflowStepTypes).mockResolvedValue(STEP_TYPES)
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(workflow())
    vi.mocked(endpoints.listAgents).mockResolvedValue([])
    vi.mocked(endpoints.listTeams).mockResolvedValue([])
    vi.mocked(endpoints.validateWorkflow).mockResolvedValue({ issues: [] })
    vi.mocked(endpoints.listWorkflowOrgRuns).mockResolvedValue([])
    vi.mocked(endpoints.countWorkflowOrgRuns).mockResolvedValue([])
    vi.mocked(endpoints.listWorkflowRuns).mockResolvedValue([])
    vi.mocked(endpoints.listStaleSideEffects).mockResolvedValue([])
  })

  it('lists workflows with trigger, status, and empty run columns', async () => {
    renderAt('/agents/workflows?view=definitions')
    const row = (await screen.findByText('Deploy guard')).closest('tr')!
    expect(row).toHaveTextContent('Ships and checks a deploy.')
    await waitFor(() => expect(row).toHaveTextContent('Manual run'))
    expect(row).toHaveTextContent('Draft')
    expect(row).toHaveTextContent('—')
    expect(screen.getByText('Active')).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('Search workflows'), {
      target: { value: 'weekly' },
    })
    expect(screen.queryByText('Deploy guard')).not.toBeInTheDocument()
    expect(screen.getByText('Dependency sweep')).toBeInTheDocument()
  })

  it('stars a workflow and lists starred workflows first', async () => {
    const { version: _version, ...summary } = workflow()
    const list = (zuluStarred: boolean) => [
      { ...summary, name: 'Alpha', slug: 'alpha' },
      { ...summary, name: 'Zulu', slug: 'zulu', starred: zuluStarred },
    ]
    vi.mocked(endpoints.listWorkflows).mockResolvedValue(list(false))
    // The list refetches after the star settles.
    vi.mocked(endpoints.starWorkflow).mockImplementation(async () => {
      vi.mocked(endpoints.listWorkflows).mockResolvedValue(list(true))
    })
    renderAt('/agents/workflows?view=definitions')

    fireEvent.click(await screen.findByRole('button', { name: 'Star Zulu' }))
    await waitFor(() =>
      expect(endpoints.starWorkflow).toHaveBeenCalledWith('acme', 'zulu'),
    )
    const names = () =>
      screen
        .getAllByRole('row')
        .slice(1)
        .map((r) => r.textContent ?? '')
    await waitFor(() => expect(names()[0]).toContain('Zulu'))
    expect(screen.getByRole('button', { name: 'Unstar Zulu' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
  })

  it('starts a run from the trigger cell of an active manual workflow', async () => {
    const active = workflow({ active_version: 2, status: 'active' })
    const { version: _version, ...summary } = active
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      summary,
      { ...summary, name: 'Draft one', slug: 'draft', status: 'draft' },
    ])
    vi.mocked(endpoints.getWorkflowVersion).mockResolvedValue(active.version)
    vi.mocked(endpoints.startWorkflowRun).mockResolvedValue(RUN)
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(active)
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      steps: [],
    })
    renderAt('/agents/workflows?view=definitions')

    const draft = (await screen.findByText('Draft one')).closest('tr')!
    await waitFor(() => expect(draft).toHaveTextContent('Manual run'))
    expect(
      within(draft).queryByRole('button', { name: /Manual run/ }),
    ).not.toBeInTheDocument()

    const row = screen.getByText('Deploy guard').closest('tr')!
    fireEvent.click(within(row).getByRole('button', { name: /Manual run/ }))
    await waitFor(() =>
      expect(endpoints.startWorkflowRun).toHaveBeenCalledWith(
        'acme',
        'deploy-guard',
        {},
      ),
    )
    expect(endpoints.getWorkflowVersion).toHaveBeenCalledWith(
      'acme',
      'deploy-guard',
      2,
      expect.anything(),
    )
    await waitFor(() => expect(window.location.search).toBe(`?run=${RUN.id}`))
  })

  it('gates the trigger cell run on the active version', async () => {
    const { version: _version, ...summary } = workflow({
      active_version: 1,
      status: 'active',
    })
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      { ...summary, active_trigger_types: [] },
      {
        ...summary,
        name: 'Old manual',
        slug: 'old-manual',
        trigger_types: [],
      },
    ])
    renderAt('/agents/workflows?view=definitions')

    const latest = (await screen.findByText('Deploy guard')).closest('tr')!
    await waitFor(() => expect(latest).toHaveTextContent('No trigger'))
    expect(
      within(latest).queryByRole('button', { name: /Manual run/ }),
    ).not.toBeInTheDocument()

    const old = screen.getByText('Old manual').closest('tr')!
    expect(
      within(old).getByRole('button', { name: /Manual run/ }),
    ).toBeInTheDocument()
  })

  it('starts one run when the trigger cell is clicked twice', async () => {
    const active = workflow({ active_version: 2, status: 'active' })
    const { version: _version, ...summary } = active
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([summary])
    let resolveVersion!: (v: typeof active.version) => void
    vi.mocked(endpoints.getWorkflowVersion).mockReturnValue(
      new Promise((resolve) => (resolveVersion = resolve)),
    )
    vi.mocked(endpoints.startWorkflowRun).mockResolvedValue(RUN)
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(active)
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      steps: [],
    })
    renderAt('/agents/workflows?view=definitions')

    const row = (await screen.findByText('Deploy guard')).closest('tr')!
    const button = await within(row).findByRole('button', {
      name: /Manual run/,
    })
    fireEvent.click(button)
    fireEvent.click(button)
    resolveVersion(active.version)
    await waitFor(() => expect(window.location.search).toBe(`?run=${RUN.id}`))
    expect(endpoints.startWorkflowRun).toHaveBeenCalledTimes(1)
  })

  it('shows runs in 30 days, the last outcome, and failures in 7 days', async () => {
    const { version: _version, ...summary } = workflow()
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      {
        ...summary,
        last_run_at: new Date().toISOString(),
        last_run_status: 'failed',
        runs_30d: 12,
      },
    ])
    // More runs than the list returns (#769).
    vi.mocked(endpoints.countWorkflowOrgRuns).mockResolvedValue([
      runCount('model_key_unavailable', { count: 2 }),
      runCount(null, { count: 700, status: 'succeeded' }),
    ])
    renderAt('/agents/workflows?view=definitions')
    const row = (await screen.findByText('Ships and checks a deploy.')).closest(
      'tr',
    )!
    await waitFor(() => expect(row).toHaveTextContent('12'))
    expect(row).toHaveTextContent('Failed')
    await waitFor(() => expect(row).toHaveTextContent('2 failed'))
    expect(row).toHaveTextContent('model_key_unavailable ×2')
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledWith(
      'acme',
      7,
      undefined,
      expect.anything(),
      undefined,
    )
  })

  it('groups failed runs by cause and filters the runs by one', async () => {
    vi.mocked(endpoints.listWorkflowOrgRuns).mockResolvedValue([
      orgRun('logzio_api_unauthorized', { id: 'run-aaaa-1' }),
      orgRun('marketplace_fetch_failed', { id: 'run-bbbb-1' }),
      orgRun('marketplace_fetch_failed', { id: 'run-bbbb-2' }),
      orgRun(null, { id: 'run-cccc-1', status: 'succeeded' }),
    ])
    // The counts take runs past the list limit (#769).
    vi.mocked(endpoints.countWorkflowOrgRuns).mockResolvedValue([
      runCount('logzio_api_unauthorized'),
      runCount('marketplace_fetch_failed', { count: 702 }),
      runCount(null, { status: 'succeeded' }),
    ])
    renderAt('/agents/workflows?view=runs')
    expect(
      await screen.findByText('703 failed runs, 2 causes.', { exact: false }),
    ).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: /^Failed/ })).toHaveTextContent(
      '703',
    )
    expect(screen.getByText('3 in the last 7 days')).toBeInTheDocument()

    fireEvent.click(
      screen.getByRole('button', { name: /^logzio_api_unauthorized/ }),
    )
    expect(
      screen.getByText('1 failed with logzio_api_unauthorized'),
    ).toBeInTheDocument()
    expect(screen.getByText('run-aaaa')).toBeInTheDocument()
    expect(screen.queryByText('run-bbbb')).not.toBeInTheDocument()
    expect(
      screen.getByRole('link', { name: 'Open Run run-aaaa of Deploy guard' }),
    ).toHaveAttribute('href', '/agents/workflows/deploy-guard/runs/run-aaaa-1')

    fireEvent.click(screen.getByRole('button', { name: 'Show all causes' }))
    expect(screen.getAllByText('run-bbbb')).toHaveLength(2)

    // Another status drops the cause filter.
    fireEvent.click(
      screen.getByRole('button', { name: /^logzio_api_unauthorized/ }),
    )
    fireEvent.click(screen.getByRole('radio', { name: /^Succeeded/ }))
    expect(await screen.findByText('run-cccc')).toBeInTheDocument()
    expect(screen.queryByText('Failure causes')).not.toBeInTheDocument()
  })

  it('sorts the runs by a column header', async () => {
    vi.mocked(endpoints.listWorkflowOrgRuns).mockResolvedValue([
      orgRun('b_reason', { created_at: '2026-12-03T00:00:00Z', id: 'run-old' }),
      orgRun('a_reason', {
        // As text, this sorts before the whole second above.
        created_at: '2026-12-03T00:00:00.100000Z',
        id: 'run-new',
      }),
    ])
    renderAt('/agents/workflows?view=runs')
    const order = () =>
      screen.getAllByText(/^run-(old|new)$/).map((el) => el.textContent)
    await waitFor(() => expect(order()).toEqual(['run-new', 'run-old']))
    expect(
      screen.getByRole('columnheader', { name: /Started/ }),
    ).toHaveAttribute('aria-sort', 'descending')

    fireEvent.click(screen.getByRole('button', { name: 'Started' }))
    expect(order()).toEqual(['run-old', 'run-new'])

    fireEvent.click(screen.getByRole('button', { name: 'Why' }))
    expect(order()).toEqual(['run-new', 'run-old'])
  })

  it('sends the workflow picked in the Run header filter to the API', async () => {
    renderAt('/agents/workflows?view=runs')
    await waitFor(() =>
      expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalled(),
    )
    fireEvent.click(
      await screen.findByRole('button', { name: 'Filter by Workflow' }),
    )
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Dependency sweep'),
    )
    await waitFor(() =>
      expect(endpoints.listWorkflowOrgRuns).toHaveBeenLastCalledWith(
        'acme',
        7,
        'sweep',
        expect.anything(),
      ),
    )
  })

  it('counts a search on the server, past the listed runs (#1336)', async () => {
    vi.mocked(endpoints.listWorkflowOrgRuns).mockResolvedValue([
      orgRun('marketplace_fetch_failed', { id: 'run-bbbb-1' }),
    ])
    vi.mocked(endpoints.countWorkflowOrgRuns).mockImplementation(
      async (_org, _days, _workflow, _signal, search) =>
        search === 'marketplace'
          ? [runCount('marketplace_fetch_failed', { count: 640 })]
          : [runCount('marketplace_fetch_failed', { count: 900 })],
    )
    renderAt('/agents/workflows?view=runs')
    expect(
      await screen.findByText('900 failed runs, 1 cause.', { exact: false }),
    ).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Search runs'), {
      target: { value: ' Marketplace ' },
    })
    expect(
      await screen.findByText('640 failed runs, 1 cause.', { exact: false }),
    ).toBeInTheDocument()
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenLastCalledWith(
      'acme',
      7,
      undefined,
      expect.anything(),
      'marketplace',
    )
  })

  it('shows why a run failed, the steps it did not reach, and retries it', async () => {
    const active = workflow({ active_version: 2, status: 'active' })
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(active)
    vi.mocked(endpoints.getWorkflowVersion).mockResolvedValue({
      ...active.version,
      graph: {
        edges: [],
        nodes: [
          node({ id: 'a', key: 'start', title: 'Start', type: 'manual' }),
          node({ id: 'b', key: 'review', title: 'Review', type: 'agent' }),
          node({ id: 'c', key: 'ship', title: 'Ship it', type: 'deploy' }),
        ],
      },
    })
    const step = {
      attempt: 1,
      error: null,
      finished_at: '2026-10-12T00:01:00Z',
      input: { agent_id: 'agt-1' },
      node_id: 'b',
      node_key: 'review',
      node_type: 'agent',
      output: {
        outcome: 'failed_external',
        reason: 'logzio_api_unauthorized',
        summary: 'Logz.io **refused** every request.',
        task_id: 'T-9',
      },
      port: 1,
      started_at: '2026-10-12T00:00:00Z',
      status: 'failed' as const,
      title: 'Review',
    }
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      closed_at: '2026-10-12T00:01:00Z',
      payload: { release: '1.2.3' },
      reason: 'logzio_api_unauthorized',
      status: 'failed',
      steps: [step],
    })
    vi.mocked(endpoints.startWorkflowRun).mockResolvedValue({
      ...RUN,
      id: 'next',
    })
    renderAt(`/agents/workflows/deploy-guard/runs/${RUN.id}`)
    expect(await screen.findByText('Why it failed')).toBeInTheDocument()
    expect(
      screen.getAllByText('logzio_api_unauthorized').length,
    ).toBeGreaterThan(0)
    expect(screen.getByText('refused').tagName).toBe('STRONG')
    expect(screen.getByRole('link', { name: 'Open task T-9' })).toHaveAttribute(
      'href',
      '/tickets/acme/T-9',
    )
    expect(await screen.findByText('Ship it')).toBeInTheDocument()
    expect(screen.getByText('Not reached')).toBeInTheDocument()
    expect(
      screen.getByText('2 steps: 1 failed, 1 not reached'),
    ).toBeInTheDocument()
    // The 7-day panel reads the runs of this workflow only (#1336).
    for (const read of [
      endpoints.listWorkflowOrgRuns,
      endpoints.countWorkflowOrgRuns,
    ]) {
      const calls = vi.mocked(read).mock.calls.map((c) => c.slice(0, 3))
      expect(calls.length).toBeGreaterThan(0)
      expect(new Set(calls.map((c) => c.join('/')))).toEqual(
        new Set(['acme/7/deploy-guard']),
      )
    }

    vi.mocked(endpoints.retryWorkflowStep).mockResolvedValue(undefined)
    fireEvent.click(screen.getByRole('button', { name: 'Retry step' }))
    fireEvent.change(await screen.findByLabelText('Note for the retry'), {
      target: { value: 'The token works now.' },
    })
    fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', {
        name: 'Retry step',
      }),
    )
    await waitFor(() =>
      expect(endpoints.retryWorkflowStep).toHaveBeenCalledWith(
        'acme',
        'deploy-guard',
        RUN.id,
        'b',
        'The token works now.',
      ),
    )

    fireEvent.click(screen.getByRole('button', { name: 'Retry run' }))
    await waitFor(() =>
      expect(endpoints.startWorkflowRun).toHaveBeenCalledWith(
        'acme',
        'deploy-guard',
        { release: '1.2.3' },
      ),
    )
  })

  it('resolves a call with an unknown outcome and retries the step', async () => {
    const effect = {
      action: 'step-email',
      created_at: new Date(Date.now() - 3_600_000).toISOString(),
      key: '["imbi-workflows", "step-email", "r1:tell"]',
      node_key: 'tell',
      retryable: true,
      run_error: 'outcome_unknown',
      run_id: RUN.id,
      run_status: 'failed' as const,
      step_input: { subject: 'Shipped 1', to: [] },
      workflow_name: 'Deploy guard',
      workflow_slug: 'deploy-guard',
    }
    vi.mocked(endpoints.listStaleSideEffects).mockResolvedValue([effect])
    vi.mocked(endpoints.resolveSideEffect).mockResolvedValue(undefined)
    renderAt('/agents/workflows?view=definitions')
    expect(
      await screen.findByText('Calls with an unknown outcome'),
    ).toBeInTheDocument()
    expect(screen.getByText('Step email')).toBeInTheDocument()
    expect(screen.getByText('subject: Shipped 1')).toBeInTheDocument()
    expect(screen.getByRole('checkbox')).toBeChecked()

    fireEvent.click(screen.getByRole('button', { name: 'Mark done' }))
    expect(
      await screen.findByText(/does not make it again\. The run opens again/),
    ).toBeInTheDocument()
    fireEvent.click(
      within(screen.getByRole('alertdialog')).getByRole('button', {
        name: 'Mark done',
      }),
    )
    await waitFor(() =>
      expect(endpoints.resolveSideEffect).toHaveBeenCalledWith('acme', {
        deployment_run_id: null,
        key: effect.key,
        resolution: 'mark_done',
        retry: true,
      }),
    )
  })

  it('confirms a deployment found in the provider and retries', async () => {
    const effect = {
      action: 'deployment',
      created_at: new Date(Date.now() - 3_600_000).toISOString(),
      key: '["imbi-workflows", "deployment", "r1:ship"]',
      node_key: 'ship',
      retryable: true,
      run_error: 'outcome_unknown',
      run_id: RUN.id,
      run_status: 'failed' as const,
      step_input: { environment: 'staging', project_id: 'p1', version: '1.2' },
      workflow_name: 'Deploy guard',
      workflow_slug: 'deploy-guard',
    }
    vi.mocked(endpoints.listStaleSideEffects).mockResolvedValue([effect])
    vi.mocked(endpoints.findSideEffectDeployments).mockResolvedValue([
      { run_id: '42', status: 'success' },
    ])
    vi.mocked(endpoints.resolveSideEffect).mockResolvedValue(undefined)
    renderAt('/agents/workflows?view=definitions')
    fireEvent.click(
      await screen.findByRole('button', { name: 'Find deployment' }),
    )
    fireEvent.click(
      await screen.findByRole('button', { name: 'Use this deployment' }),
    )
    expect(
      await screen.findByText(/records deployment 42 as the result/),
    ).toBeInTheDocument()
    fireEvent.click(
      within(screen.getByRole('alertdialog')).getByRole('button', {
        name: 'Use deployment',
      }),
    )
    await waitFor(() =>
      expect(endpoints.resolveSideEffect).toHaveBeenCalledWith('acme', {
        deployment_run_id: '42',
        key: effect.key,
        resolution: 'mark_done',
        retry: true,
      }),
    )
    expect(endpoints.findSideEffectDeployments).toHaveBeenCalledWith(
      'acme',
      effect.key,
      expect.anything(),
    )
  })

  it('says when the provider has no deployment of the call', async () => {
    vi.mocked(endpoints.listStaleSideEffects).mockResolvedValue([
      {
        action: 'deployment',
        created_at: new Date(Date.now() - 3_600_000).toISOString(),
        key: '["imbi-workflows", "deployment", "r1:ship"]',
        node_key: 'ship',
        retryable: false,
        run_error: 'outcome_unknown',
        run_id: RUN.id,
        run_status: 'failed' as const,
        step_input: null,
        workflow_name: 'Deploy guard',
        workflow_slug: 'deploy-guard',
      },
    ])
    vi.mocked(endpoints.findSideEffectDeployments).mockResolvedValue([])
    renderAt('/agents/workflows?view=definitions')
    fireEvent.click(
      await screen.findByRole('button', { name: 'Find deployment' }),
    )
    expect(
      await screen.findByText(/has no deployment of this version/),
    ).toBeInTheDocument()
  })

  it('hides calls with an unknown outcome without workflow:recover', async () => {
    auth.user = {
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: ['workflow:read'] },
      ],
      permissions: [],
    }
    renderAt('/agents/workflows?view=definitions')
    expect(await screen.findByText('Deploy guard')).toBeInTheDocument()
    expect(endpoints.listStaleSideEffects).not.toHaveBeenCalled()
  })

  it('lists the steps to add by name, and by purpose', async () => {
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(await screen.findByRole('button', { name: 'Add step' }))
    const dialog = screen.getByRole('dialog', { name: 'Add step' })
    // Nothing follows a Wait step yet, so there is no suggestion.
    expect(dialog).toHaveTextContent('After Let traffic settle')
    const expectSteps = (...names: RegExp[]) => {
      const rows = within(dialog).getAllByRole('listitem')
      expect(rows).toHaveLength(names.length)
      rows.forEach((row, i) =>
        expect(within(row).getByRole('button')).toHaveAccessibleName(names[i]),
      )
    }
    expectSteps(/^Agent task/, /^Deploy/, /^Model decision/, /^Wait/)
    fireEvent.click(within(dialog).getByRole('button', { name: /^Decide/ }))
    expectSteps(/^Model decision/)
    // A search looks in every group.
    fireEvent.change(within(dialog).getByLabelText('Search steps'), {
      target: { value: 'ship release' },
    })
    expectSteps(/^Deploy/)
  })

  it('test runs the workflow and shows a step output', async () => {
    vi.mocked(endpoints.testRunWorkflow).mockResolvedValue({
      skipped: [],
      steps: [
        {
          key: 'settle',
          node_id: 'b',
          output: { waited: '10m' },
          port: 0,
          port_name: '',
          title: 'Let traffic settle',
          type: 'wait',
        },
      ],
    })
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(await screen.findByRole('button', { name: 'Test run' }))
    expect(
      await screen.findByText('Test run finished · 1 steps ran · 0 skipped'),
    ).toBeInTheDocument()
    fireEvent.click(screen.getByText('sample').closest('button')!)
    expect(screen.getByRole('button', { name: 'Output' })).toBeInTheDocument()
    expect(screen.getByText(/"waited": "10m"/)).toBeInTheDocument()
  })

  it('starts a run, shows its steps, and cancels it', async () => {
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(
      workflow({ active_version: 2, status: 'active' }),
    )
    vi.mocked(endpoints.startWorkflowRun).mockResolvedValue(RUN)
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      status: 'running',
      steps: [
        {
          attempt: 1,
          error: null,
          finished_at: null,
          input: { duration: '10m' },
          node_id: 'b',
          node_key: 'settle',
          node_type: 'wait',
          output: null,
          port: null,
          started_at: '2026-10-12T00:00:01Z',
          status: 'running',
          title: 'Let traffic settle',
        },
      ],
    })
    vi.mocked(endpoints.cancelWorkflowRun).mockResolvedValue({
      ...RUN,
      cancel_requested: true,
    })
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(await screen.findByRole('button', { name: 'Run' }))
    await waitFor(() =>
      expect(endpoints.startWorkflowRun).toHaveBeenCalledWith(
        'acme',
        'deploy-guard',
        {},
      ),
    )
    expect(await screen.findByText('Running')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel run' }))
    await waitFor(() =>
      expect(endpoints.cancelWorkflowRun).toHaveBeenCalledWith(
        'acme',
        'deploy-guard',
        RUN.id,
      ),
    )
  })

  it('stays on the next page when a start ends after the user left', async () => {
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(
      workflow({ active_version: 2, status: 'active' }),
    )
    let finish: (run: typeof RUN) => void = () => {}
    vi.mocked(endpoints.startWorkflowRun).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(await screen.findByRole('button', { name: 'Run' }))
    await waitFor(() => expect(endpoints.startWorkflowRun).toHaveBeenCalled())
    act(() => {
      window.history.pushState(null, '', '/agents/workflows?view=definitions')
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
    await screen.findByRole('link', { name: 'New workflow' })
    await act(async () => finish(RUN))
    expect(window.location.pathname).toBe('/agents/workflows')
    expect(window.location.search).toBe('?view=definitions')
  })

  it.each([
    ['?days=30&workflow=other', 'days=30&workflow=other&view=runs'],
    ['?view=definitions&q=x', 'view=runs'],
  ])('links back to the runs with their filters (%s)', async (last, back) => {
    recordSearch('/agents/workflows', last)
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(workflow())
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      status: 'failed',
      steps: [],
    })
    renderAt(`/agents/workflows/deploy-guard/runs/${RUN.id}`)
    const query = new URLSearchParams(back)
    expect(await screen.findByRole('link', { name: 'Runs' })).toHaveAttribute(
      'href',
      `/agents/workflows?${query}`,
    )
    query.set('workflow', 'deploy-guard')
    expect(
      await screen.findByRole('link', { name: 'All runs of this workflow' }),
    ).toHaveAttribute('href', `/agents/workflows?${query}`)
  })

  it('keeps the results of a run and of a test run apart', async () => {
    vi.mocked(endpoints.testRunWorkflow).mockResolvedValue({
      skipped: [],
      steps: [
        {
          key: 'settle',
          node_id: 'b',
          output: { from: 'test' },
          port: 0,
          port_name: '',
          title: 'Let traffic settle',
          type: 'wait',
        },
      ],
    })
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      status: 'succeeded',
      steps: [
        {
          attempt: 1,
          error: null,
          finished_at: '2026-10-12T00:00:06Z',
          input: {},
          node_id: 'b',
          node_key: 'settle',
          node_type: 'wait',
          output: { from: 'run' },
          port: 0,
          started_at: '2026-10-12T00:00:01Z',
          status: 'succeeded',
          title: 'Let traffic settle',
        },
      ],
    })
    renderAt(`/agents/workflows/deploy-guard?run=${RUN.id}`)
    const runRow = () =>
      screen.findByRole('button', { name: /^Succeeded.*Let traffic settle/ })
    const duration = (await runRow()).lastElementChild!.textContent
    expect(duration).toMatch(/5/)

    // A test run changes the side panel, not the rows of the run.
    fireEvent.click(screen.getByRole('button', { name: 'Test run' }))
    await screen.findByText('Test run finished · 1 steps ran · 0 skipped')
    await openTab(/^Runs/)
    expect((await runRow()).lastElementChild).toHaveTextContent(duration!)

    fireEvent.click(await runRow())
    expect(screen.getByText(/"from": "run"/)).toBeInTheDocument()
    fireEvent.click(screen.getByText('sample').closest('button')!)
    expect(screen.getByText(/"from": "test"/)).toBeInTheDocument()
  })

  it('asks for the inputs of the active version, not the latest', async () => {
    const latest = workflow({
      active_version: 1,
      latest_version: 2,
      status: 'active',
    })
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(latest)
    vi.mocked(endpoints.getWorkflowVersion).mockResolvedValue({
      ...latest.version,
      graph: {
        edges: [],
        nodes: [
          node({
            id: 'a',
            key: 'start',
            params: { inputs: [{ name: 'release', type: 'string' }] },
            title: 'Start',
            type: 'manual',
          }),
        ],
      },
      version: 1,
    })
    vi.mocked(endpoints.startWorkflowRun).mockResolvedValue(RUN)
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      steps: [],
    })
    renderAt('/agents/workflows/deploy-guard')
    const run = await screen.findByRole('button', { name: 'Run' })
    await waitFor(() => expect(run).toBeEnabled())
    fireEvent.click(run)
    const start = await screen.findByRole('button', { name: 'Start run' })
    // The input is required: an empty value cannot start the run.
    expect(start).toBeDisabled()
    fireEvent.change(screen.getByLabelText(/release/), {
      target: { value: '1.2.3' },
    })
    fireEvent.click(start)
    await waitFor(() =>
      expect(endpoints.startWorkflowRun).toHaveBeenCalledWith(
        'acme',
        'deploy-guard',
        { release: '1.2.3' },
      ),
    )
    expect(endpoints.getWorkflowVersion).toHaveBeenCalledWith(
      'acme',
      'deploy-guard',
      1,
      expect.anything(),
    )
  })

  it('shows a newer saved version and activates it', async () => {
    const stale = workflow({
      active_version: 1,
      latest_version: 2,
      status: 'active',
    })
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(stale)
    vi.mocked(endpoints.getWorkflowVersion).mockResolvedValue({
      ...stale.version,
      version: 1,
    })
    vi.mocked(endpoints.activateWorkflow).mockResolvedValue({
      ...stale,
      active_version: 2,
    })
    renderAt('/agents/workflows/deploy-guard')
    expect(
      await screen.findByText('Active: v1 · Saved: v2'),
    ).toBeInTheDocument()
    const run = screen.getByRole('button', { name: 'Run' })
    await waitFor(() => expect(run).toBeEnabled())
    expect(run).toHaveAttribute(
      'title',
      'Starts a run of v1, the active version.',
    )
    fireEvent.click(screen.getByRole('button', { name: 'Activate v2' }))
    await waitFor(() =>
      expect(endpoints.activateWorkflow).toHaveBeenCalledWith(
        'acme',
        'deploy-guard',
        2,
      ),
    )
    expect(await screen.findByText('Saved · v2')).toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: 'Activate v2' }),
    ).not.toBeInTheDocument()
    expect(run).toHaveAttribute(
      'title',
      'Starts a run of v2, the active version.',
    )
  })

  it.each([
    ['the active version is the latest', 2, 'active'],
    ['the workflow is paused', 1, 'paused'],
  ] as const)('hides Activate when %s', async (_, active_version, status) => {
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(
      workflow({ active_version, latest_version: 2, status }),
    )
    renderAt('/agents/workflows/deploy-guard')
    expect(await screen.findByText('Saved · v2')).toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: /^Activate v/ }),
    ).not.toBeInTheDocument()
  })

  it('shows a skipped run as a duplicate and links to the first', async () => {
    const first = { ...RUN, id: '9d8e7f6a-0000-4000-8000-000000000002' }
    const skipped = {
      ...RUN,
      closed_at: RUN.created_at,
      dedupe_key: 'octo/imbi:abc123',
      duplicate_of: first.id,
      origin_id: 'hook',
      origin_kind: 'webhook',
      status: 'skipped' as const,
    }
    vi.mocked(endpoints.listWorkflowRuns).mockResolvedValue([skipped, first])
    vi.mocked(endpoints.getWorkflowRun).mockImplementation(
      async (_o, _s, id) => ({
        ...(id === first.id ? first : skipped),
        steps: [],
      }),
    )
    renderAt(`/agents/workflows/deploy-guard?run=${skipped.id}`)
    const note = await screen.findByText(/^Skipped: duplicate of/)
    expect(note).toHaveTextContent('octo/imbi:abc123')
    expect(screen.queryByText('This run has no steps.')).not.toBeInTheDocument()
    fireEvent.click(within(note).getByRole('button', { name: 'run 9d8e7f6a' }))
    await waitFor(() =>
      expect(
        vi.mocked(endpoints.getWorkflowRun).mock.calls.map((c) => c[2]),
      ).toContain(first.id),
    )
    expect(
      await screen.findByText(`Run ${first.id.slice(0, 8)} · v2 · Queued`),
    ).toBeInTheDocument()
  })

  it('links a run started by a workflow to the run that started it', async () => {
    const child = {
      ...RUN,
      origin: {
        kind: 'workflow',
        parent_node_id: 'n1',
        parent_run_id: 'r-parent',
        parent_workflow: 'triage',
      },
      origin_id: 'r-parent',
      origin_kind: 'workflow',
    }
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...child,
      steps: [],
    })
    renderAt(`/agents/workflows/deploy-guard/runs/${child.id}`)

    expect(
      await screen.findByRole('link', { name: 'Started by workflow triage' }),
    ).toHaveAttribute('href', '/agents/workflows/triage/runs/r-parent')
  })

  it('links a waiting Run workflow step to the run it started', async () => {
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      status: 'running',
      steps: [
        {
          attempt: 1,
          child_run: { run_id: 'r-child', workflow: 'fix' },
          error: null,
          finished_at: null,
          input: {},
          node_id: 'b',
          node_key: 'settle',
          node_type: 'run_workflow',
          output: null,
          port: null,
          started_at: '2026-10-12T00:00:01Z',
          status: 'running',
          title: 'Let traffic settle',
        },
      ],
    })
    renderAt(`/agents/workflows/deploy-guard/runs/${RUN.id}`)

    expect(
      await screen.findByRole('link', { name: 'Open the run it started' }),
    ).toHaveAttribute('href', '/agents/workflows/fix/runs/r-child')
  })

  it('saves a dedupe key and window from the settings', async () => {
    vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
    renderAt('/agents/workflows/deploy-guard')
    await openTab('Settings')
    const key = await screen.findByLabelText('Dedupe key')
    expect(screen.queryByLabelText('Dedupe window (days)')).toBeNull()
    fireEvent.change(key, {
      target: { value: '{{ trigger.payload.repository.full_name }}' },
    })
    fireEvent.change(screen.getByLabelText('Dedupe window (days)'), {
      target: { value: '14' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(endpoints.updateWorkflow).toHaveBeenCalled())
    const body = vi.mocked(endpoints.updateWorkflow).mock.calls[0][2]
    expect(body.settings).toMatchObject({
      dedupe_key: '{{ trigger.payload.repository.full_name }}',
      dedupe_window_seconds: 1_209_600,
    })
  })

  it('saves the ticket comment on failure from the settings', async () => {
    vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
    renderAt('/agents/workflows/deploy-guard')
    await openTab('Settings')
    const box = await screen.findByRole('checkbox', {
      name: /Comment on the ticket that started the run/,
    })
    expect(box).not.toBeChecked()
    fireEvent.click(box)
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(endpoints.updateWorkflow).toHaveBeenCalled())
    const body = vi.mocked(endpoints.updateWorkflow).mock.calls[0][2]
    expect(body.settings).toMatchObject({
      notify_ticket_on_failure: true,
      on_failure: 'notify_owner_team',
    })
  })

  it('keeps a partial dedupe window while it is typed', async () => {
    vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
    renderAt('/agents/workflows/deploy-guard')
    await openTab('Settings')
    fireEvent.change(await screen.findByLabelText('Dedupe key'), {
      target: { value: '{{ trigger.service }}' },
    })
    const field = screen.getByLabelText('Dedupe window (days)')
    fireEvent.change(field, { target: { value: '0' } })
    expect(field).toHaveValue(0)
    fireEvent.change(field, { target: { value: '0.5' } })
    expect(field).toHaveValue(0.5)
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(endpoints.updateWorkflow).toHaveBeenCalled())
    const body = vi.mocked(endpoints.updateWorkflow).mock.calls[0][2]
    expect(body.settings).toMatchObject({ dedupe_window_seconds: 43_200 })
  })

  it('resets an invalid dedupe window to the saved value on blur', async () => {
    vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
    renderAt('/agents/workflows/deploy-guard')
    await openTab('Settings')
    fireEvent.change(await screen.findByLabelText('Dedupe key'), {
      target: { value: '{{ trigger.service }}' },
    })
    const field = screen.getByLabelText('Dedupe window (days)')
    fireEvent.change(field, { target: { value: '14' } })
    fireEvent.change(field, { target: { value: '-1' } })
    expect(field).toHaveValue(-1)
    fireEvent.blur(field)
    expect(field).toHaveValue(14)
  })

  it('keeps the saved dedupe window for unparsable input', async () => {
    vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
    renderAt('/agents/workflows/deploy-guard')
    await openTab('Settings')
    fireEvent.change(await screen.findByLabelText('Dedupe key'), {
      target: { value: '{{ trigger.service }}' },
    })
    const field = screen.getByLabelText('Dedupe window (days)')
    fireEvent.change(field, { target: { value: '14' } })
    // A browser reports text such as `14e` as an empty value with
    // validity.badInput set; jsdom does not, so stub it.
    Object.defineProperty(field, 'validity', {
      configurable: true,
      value: { badInput: true },
    })
    fireEvent.change(field, { target: { value: '' } })
    fireEvent.blur(field)
    expect(field).toHaveValue(14)
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(endpoints.updateWorkflow).toHaveBeenCalled())
    const body = vi.mocked(endpoints.updateWorkflow).mock.calls[0][2]
    expect(body.settings).toMatchObject({ dedupe_window_seconds: 1_209_600 })
  })

  it('shows a dedupe validation error in the settings', async () => {
    vi.mocked(endpoints.validateWorkflow).mockResolvedValue({
      issues: [
        {
          code: 'dedupe_window_without_key',
          edge_index: null,
          message: 'A dedupe window needs a dedupe key',
          node_id: null,
          severity: 'error',
        },
      ],
    })
    renderAt('/agents/workflows/deploy-guard')
    await openTab('Settings')
    fireEvent.change(await screen.findByLabelText('Dedupe key'), {
      target: { value: '{{ trigger.sha }}' },
    })
    expect(
      await screen.findByText('A dedupe window needs a dedupe key'),
    ).toBeInTheDocument()
  })

  it('hides Cancel run after the API refuses it with 403', async () => {
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(
      workflow({ active_version: 2, status: 'active' }),
    )
    vi.mocked(endpoints.startWorkflowRun).mockResolvedValue(RUN)
    vi.mocked(endpoints.getWorkflowRun).mockResolvedValue({
      ...RUN,
      status: 'running',
      steps: [],
    })
    vi.mocked(endpoints.cancelWorkflowRun).mockRejectedValue(
      new ApiError(403, 'Forbidden', {
        detail: 'Only owner team can cancel this workflow',
      }),
    )
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(await screen.findByRole('button', { name: 'Run' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel run' }))
    await waitFor(() =>
      expect(
        screen.queryByRole('button', { name: 'Cancel run' }),
      ).not.toBeInTheDocument(),
    )
  })

  it('puts the page in the zone shell with view tabs', async () => {
    renderAt('/agents/workflows?view=definitions')
    await screen.findByText('Deploy guard')
    expect(
      screen.getByRole('heading', { level: 1, name: 'Workflows' }),
    ).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Definitions/ })).toHaveAttribute(
      'aria-current',
      'page',
    )
    expect(screen.getByRole('link', { name: 'Runs' })).toBeInTheDocument()
  })

  it('opens on Runs when the organization has workflows', async () => {
    renderAt('/agents/workflows')
    await waitFor(() =>
      expect(screen.getByRole('link', { name: 'Runs' })).toHaveAttribute(
        'aria-current',
        'page',
      ),
    )
    const tabs = within(
      screen.getByRole('navigation', { name: 'Page sections' }),
    )
      .getAllByRole('link')
      .map((t) => t.textContent)
    expect(tabs[0]).toBe('Runs')
  })

  it('hides a column from the column picker and remembers it', async () => {
    renderAt('/agents/workflows?view=definitions')
    await screen.findByText('Deploy guard')
    expect(
      screen.getByRole('columnheader', { name: /Author/ }),
    ).toBeInTheDocument()
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Author' }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('columnheader', { name: /Author/ }),
      ).not.toBeInTheDocument(),
    )
    // The choice is stored, so a new visit keeps it.
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.workflows',
      '["author"]',
    )
  })

  it('hides New workflow without workflow:create', async () => {
    auth.user = {
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: ['workflow:read'] },
      ],
      permissions: ['workflow:read'],
    }
    renderAt('/agents/workflows?view=definitions')
    await screen.findByText('Deploy guard')
    expect(screen.queryByText('New workflow')).not.toBeInTheDocument()
  })

  it('lets a member of the owner team delete without workflow:delete', async () => {
    writer('platform')
    vi.mocked(endpoints.deleteWorkflow).mockResolvedValue(undefined)
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(
      await screen.findByRole('button', { name: 'Delete workflow' }),
    )
    const dialog = await screen.findByRole('alertdialog')
    fireEvent.click(
      within(dialog).getByRole('button', { name: 'Delete workflow' }),
    )
    await waitFor(() =>
      expect(endpoints.deleteWorkflow).toHaveBeenCalledWith(
        'acme',
        'deploy-guard',
      ),
    )
  })

  it('hides Delete from another team without workflow:delete', async () => {
    writer('web')
    renderAt('/agents/workflows/deploy-guard')
    await screen.findByRole('button', { name: 'Save' })
    expect(
      screen.queryByRole('button', { name: 'Delete workflow' }),
    ).not.toBeInTheDocument()
  })

  it('adds a step from the dialog and saves a new version', async () => {
    vi.mocked(endpoints.updateWorkflow).mockImplementation(
      async (_o, _s, body) =>
        workflow({
          latest_version: 3,
          version: { ...workflow().version, graph: body.graph, version: 3 },
        }),
    )
    renderAt('/agents/workflows/deploy-guard')
    expect(await screen.findByText('Let traffic settle')).toBeInTheDocument()
    expect(screen.getByText('Saved · v2')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Add step' }))
    fireEvent.click(screen.getByRole('button', { name: /Ship a release/ }))
    expect(screen.getByText('Unsaved changes')).toBeInTheDocument()
    // The new step is selected.
    expect(screen.getByLabelText('Step title')).toHaveValue('Deploy')

    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    const body = await savedBody()
    const added = body.graph.nodes.find((n) => n.type === 'deploy')!
    expect(added.key).toBe('deploy')
    expect(body.graph.edges).toContainEqual({
      port: 0,
      source: 'b',
      target: added.id,
    })
    expect(await screen.findByText('Saved · v3')).toBeInTheDocument()
  })

  it('inserts a step into a connection from the Then list', async () => {
    vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(await screen.findByRole('button', { name: /^Start/ }))
    // With no layout, the split takes each pointer event as a resize.
    fireEvent.keyDown(screen.getByRole('button', { name: 'Change Next' }), {
      key: 'Enter',
    })
    fireEvent.click(
      await screen.findByRole('menuitem', { name: 'Insert a step here' }),
    )
    // The dialog opens on the steps that follow a manual run.
    fireEvent.click(await screen.findByRole('button', { name: /^All steps/ }))
    fireEvent.click(
      await screen.findByRole('button', { name: /Ship a release/ }),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    const { graph } = await savedBody()
    const added = graph.nodes.find((n) => n.type === 'deploy')!
    expect(graph.edges).toEqual([
      { port: 0, source: 'a', target: added.id },
      { port: 0, source: added.id, target: 'b' },
    ])
  })

  it('shows the workflow as a map and selects a step in it', async () => {
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(await screen.findByRole('radio', { name: 'Map' }))
    expect(screen.queryByLabelText('Step title')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Let traffic settle/ }))
    expect(screen.getByLabelText('Step title')).toHaveValue(
      'Let traffic settle',
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'imbi:workflows:editor-view',
      '"map"',
    )
  })

  it('lists the versions and marks the active one', async () => {
    const { version } = workflow()
    vi.mocked(endpoints.getWorkflow).mockResolvedValue(
      workflow({ active_version: 1, status: 'active' }),
    )
    vi.mocked(endpoints.getWorkflowVersion).mockResolvedValue(version)
    vi.mocked(endpoints.listWorkflowVersions).mockResolvedValue([
      version,
      { ...version, version: 1 },
    ])
    renderAt('/agents/workflows/deploy-guard')
    await openTab(/^Versions/)
    const rows = await screen.findAllByRole('listitem')
    expect(rows.map((r) => r.textContent?.includes('Active'))).toEqual([
      false,
      true,
    ])
  })

  it('moves the connections of a case that moves', async () => {
    renderCaseWorkflow(['A', 'B'], [{ port: 1, source: 'c', target: 'b' }])

    fireEvent.click(await screen.findByText('Route'))
    fireEvent.click(screen.getByRole('button', { name: 'Move case 2 up' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    const body = await savedBody()
    expect(body.graph.edges).toEqual([{ port: 0, source: 'c', target: 'b' }])
    expect(body.graph.nodes.find((saved) => saved.id === 'c')?.params).toEqual(
      expect.objectContaining({
        cases: [
          expect.objectContaining({ label: 'B' }),
          expect.objectContaining({ label: 'A' }),
        ],
      }),
    )
  })

  it('drops the connections of the cases a switch to boolean removes', async () => {
    renderCaseWorkflow([null, 'B'], [{ port: 1, source: 'c', target: 'b' }])

    fireEvent.click(await screen.findByText('Route'))
    fireEvent.click(screen.getByRole('radio', { name: 'Boolean' }))
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Switching to Boolean removes 1 case and 1 connection.',
    )
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect((await savedBody()).graph.edges).toEqual([])
  })

  it('shows the cases of a read-only workflow without edits', async () => {
    auth.user = {
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: ['workflow:read'] },
      ],
      permissions: ['workflow:read'],
    }
    renderCaseWorkflow(['A', 'B'], [])

    fireEvent.click(await screen.findByText('Route'))

    expect(screen.getByRole('radio', { name: 'Boolean' })).toBeDisabled()
    expect(screen.getByRole('radio', { name: 'Case' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Add case' })).toBeDisabled()
    expect(
      screen.getByRole('button', { name: 'Move case 1 down' }),
    ).toBeDisabled()
    expect(
      screen.getByRole('button', { name: 'Move case 2 up' }),
    ).toBeDisabled()
  })

  it.each([1, 2])(
    'opens the entry point of a trigger value when there is one (%i)',
    async (count) => {
      const base = workflow()
      const starts = ['a', 'a2'].slice(0, count)
      vi.mocked(endpoints.getWorkflow).mockResolvedValue(
        workflow({
          version: {
            ...base.version,
            graph: {
              edges: starts.map((source) => ({ port: 0, source, target: 'b' })),
              nodes: [
                ...starts.map((id) =>
                  node({ id, key: id, title: `Start ${id}`, type: 'manual' }),
                ),
                node({
                  id: 'b',
                  key: 'settle',
                  params: { duration: '{{ trigger.wait }}' },
                  title: 'Let traffic settle',
                }),
              ],
            },
          },
        }),
      )
      renderAt('/agents/workflows/deploy-guard')
      fireEvent.click(await screen.findByText('Let traffic settle'))
      const uses = screen.getByRole('region', { name: 'Uses values from' })
      expect(uses).toHaveTextContent('Trigger · 1 value')
      const chip = within(uses).queryByRole('button')
      if (count > 1) {
        expect(chip).not.toBeInTheDocument()
        return
      }
      fireEvent.click(chip!)
      expect(screen.getByLabelText('Step title')).toHaveValue('Start a')
    },
  )

  it('lets a reader follow the outputs and open the rows', async () => {
    auth.user = {
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: ['workflow:read'] },
      ],
      permissions: ['workflow:read'],
    }
    renderCaseWorkflow(['A'], [{ port: 0, source: 'c', target: 'b' }])

    fireEvent.click(await screen.findByText('Route'))
    fireEvent.click(screen.getByRole('button', { name: /^Timeout/ }))
    expect(screen.getByLabelText('Timeout (seconds)')).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: /^Key/ }))
    expect(screen.getByLabelText('Key')).toBeDisabled()

    const then = screen.getByRole('region', { name: 'Then' })
    fireEvent.click(
      within(then).getByRole('button', { name: /^Let traffic settle/ }),
    )
    expect(screen.getByLabelText('Step title')).toHaveValue(
      'Let traffic settle',
    )
  })

  it('keeps an edit made during the first save of a new workflow', async () => {
    vi.mocked(endpoints.listTeams).mockResolvedValue([
      { id: 'team-1', name: 'Platform', slug: 'platform' },
    ] as Awaited<ReturnType<typeof endpoints.listTeams>>)
    let finish: (w: Workflow) => void = () => undefined
    vi.mocked(endpoints.createWorkflow).mockReturnValue(
      new Promise((resolve) => (finish = resolve)),
    )
    vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
    renderAt('/agents/workflows/new')
    await openTab('Settings')
    fireEvent.click(await screen.findByLabelText(/Owner team/))
    fireEvent.click(await screen.findByRole('option', { name: 'Platform' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(endpoints.createWorkflow).toHaveBeenCalled())
    // Edit while the save is pending.
    fireEvent.change(screen.getByLabelText('Workflow name'), {
      target: { value: 'Edited during save' },
    })
    finish(workflow())

    await waitFor(() =>
      expect(screen.getByText('Unsaved changes')).toBeInTheDocument(),
    )
    expect(window.location.pathname).toBe('/agents/workflows/new')
    expect(screen.getByLabelText('Workflow name')).toHaveValue(
      'Edited during save',
    )

    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(window.location.pathname).toBe('/agents/workflows/deploy-guard'),
    )
    const [, slug, body] = vi.mocked(endpoints.updateWorkflow).mock.calls[0]
    expect(slug).toBe('deploy-guard')
    expect(body.name).toBe('Edited during save')
  })

  it('keeps a prompt edit made during the first save of a new workflow', async () => {
    vi.mocked(endpoints.listWorkflowStepTypes).mockResolvedValue([
      ...STEP_TYPES,
      stepType({
        category: 'action',
        description: 'Sends a prompt to an AI model',
        label: 'LLM Call',
        params_schema: { properties: {}, type: 'object' },
        type: 'llm_call',
      }),
    ])
    vi.mocked(endpoints.listAIModels).mockResolvedValue([
      {
        enabled: true,
        id: 'm1',
        model_id: 'claude-x',
        model_type: 'generative',
        slug: 'claude',
        supports_structured_output: true,
      } as Awaited<ReturnType<typeof endpoints.listAIModels>>[number],
    ])
    vi.mocked(endpoints.listTeams).mockResolvedValue([
      { id: 'team-1', name: 'Platform', slug: 'platform' },
    ] as Awaited<ReturnType<typeof endpoints.listTeams>>)
    let finish: (w: Workflow) => void = () => undefined
    vi.mocked(endpoints.createWorkflow).mockReturnValue(
      new Promise((resolve) => (finish = resolve)),
    )
    vi.mocked(endpoints.createPromptVersion).mockResolvedValue({
      n: 1,
    } as Awaited<ReturnType<typeof endpoints.createPromptVersion>>)
    vi.mocked(endpoints.updateWorkflow).mockResolvedValue(workflow())
    renderAt('/agents/workflows/new')
    await openTab('Settings')
    fireEvent.click(await screen.findByLabelText(/Owner team/))
    fireEvent.click(await screen.findByRole('option', { name: 'Platform' }))
    await openTab('Editor')
    fireEvent.click(screen.getByRole('button', { name: 'Add entry point' }))
    fireEvent.click(screen.getByRole('button', { name: /^Manual run/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Add step' }))
    fireEvent.click(
      await screen.findByRole('button', { name: /^LLM Call\s*Sends/ }),
    )
    fireEvent.click(await screen.findByLabelText('Model'))
    fireEvent.click(await screen.findByRole('option', { name: /claude/ }))
    const user = await screen.findByLabelText('User message *')
    fireEvent.change(user, { target: { value: 'Before the save' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(endpoints.createWorkflow).toHaveBeenCalled())
    // Edit the prompt while the save is pending.
    fireEvent.change(screen.getByLabelText('User message *'), {
      target: { value: 'Edited during save' },
    })
    finish(workflow())

    await waitFor(() => expect(endpoints.updateWorkflow).toHaveBeenCalled())
    expect(await screen.findByText('Unsaved changes')).toBeInTheDocument()
    expect(window.location.pathname).toBe('/agents/workflows/new')

    vi.mocked(endpoints.createPromptVersion).mockClear()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(window.location.pathname).toBe('/agents/workflows/deploy-guard'),
    )
    const [, , version] = vi.mocked(endpoints.createPromptVersion).mock.calls[0]
    expect(version.messages).toEqual([
      { content: 'Edited during save', role: 'user' },
    ])
  })

  it('offers the triggers for a new entry point', async () => {
    vi.mocked(endpoints.listWorkflowStepTypes).mockResolvedValue([
      ...STEP_TYPES,
      stepType({
        category: 'trigger',
        description: 'A ticket changes state',
        label: 'Ticket state changed',
        trigger: true,
        type: 'ticket_state_changed',
      }),
    ])
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(
      await screen.findByRole('button', { name: 'Add entry point' }),
    )
    const dialog = screen.getByRole('dialog', { name: 'Add entry point' })
    expect(within(dialog).getAllByRole('listitem')).toHaveLength(2)
    fireEvent.click(
      within(dialog).getByRole('button', { name: /^Ticket state changed/ }),
    )
    expect(screen.getByText('Starts nothing')).toBeInTheDocument()
  })

  it('shows the type and the key of the selected step', async () => {
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(
      await screen.findByRole('button', { name: /^Let traffic settle/ }),
    )
    expect(screen.getAllByText('settle')[0].parentElement).toHaveTextContent(
      'Wait · settle',
    )
  })

  it('shows the agent that an agent step runs', async () => {
    vi.mocked(endpoints.listAgents).mockResolvedValue([agent()])
    const base = workflow()
    vi.mocked(endpoints.getWorkflow).mockResolvedValue({
      ...base,
      version: {
        ...base.version,
        graph: {
          edges: [],
          nodes: [
            node({
              id: 'c',
              key: 'triage',
              params: { agent_id: 'agt-1', instruction: 'Triage the issue' },
              title: 'Agent task',
              type: 'agent',
            }),
            node({
              id: 'd',
              key: 'follow_up',
              params: { agent_id: 'gone', instruction: 'Follow up' },
              position: { x: 320, y: 0 },
              title: 'Agent task',
              type: 'agent',
            }),
          ],
        },
      },
    })
    renderAt('/agents/workflows/deploy-guard')
    expect(await screen.findByText('Agent · Mender')).toBeInTheDocument()
    // The other agent is gone, so its step shows the type only.
    expect(
      screen.getByRole('button', { name: /^Agent task\s*Agent task$/ }),
    ).toBeInTheDocument()
  })

  it('marks steps that need configuration', async () => {
    vi.mocked(endpoints.validateWorkflow).mockResolvedValue({
      issues: [
        {
          code: 'missing_param',
          edge_index: null,
          message: 'duration is required',
          node_id: 'b',
          severity: 'warning',
        },
      ],
    })
    renderAt('/agents/workflows/deploy-guard')
    expect(
      await screen.findByText(
        '1 step needs configuration',
        {},
        { timeout: 2000 },
      ),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('img', { name: 'duration is required' }),
    ).toBeInTheDocument()
  })

  it('deletes the selected step with the Delete key', async () => {
    renderAt('/agents/workflows/deploy-guard')
    fireEvent.click(await screen.findByText('Let traffic settle'))
    fireEvent.keyDown(window, { key: 'Delete' })
    expect(screen.queryByText('Let traffic settle')).not.toBeInTheDocument()
    expect(screen.getByText('Select a step to edit it.')).toBeInTheDocument()
  })
})
