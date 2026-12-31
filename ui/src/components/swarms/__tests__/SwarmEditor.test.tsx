import { Route, Routes } from 'react-router-dom'

import { toast } from 'sonner'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { SwarmsManagement } from '../SwarmsManagement'
import type { Swarm, SwarmVersionDetail } from '../types'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  activateSwarm: vi.fn(),
  createSwarm: vi.fn(),
  exportSwarmVersion: vi.fn(),
  getAgentPlatformConfig: vi.fn(),
  getSwarm: vi.fn(),
  getSwarmSchema: vi.fn(),
  getSwarmVersion: vi.fn(),
  listAgents: vi.fn(),
  listSlackChannels: vi.fn().mockResolvedValue({ channels: [] }),
  listTeams: vi.fn(),
  renderSwarmToml: vi.fn(),
  saveSwarm: vi.fn(),
  setSwarmSlack: vi.fn(),
}))

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const auth = vi.hoisted(() => ({
  user: {
    is_admin: false,
    organizations: [
      {
        organization_slug: 'acme',
        permissions: ['agent:read', 'swarm:read', 'swarm:write'],
      },
    ],
    permissions: [] as string[],
  },
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }))

const SWARM: Swarm = {
  active_version: null,
  agent_id: 'agent-1',
  created_at: '',
  created_by: '',
  description: '',
  draft_version: 1,
  id: 's1',
  name: 'Bump',
  origin: 'imbi',
  owner_team: { id: 't', name: 'Platform', slug: 'platform' },
  slack_channel: null,
  slack_notify: true,
  slug: 'bump',
  updated_at: '',
}

const VERSION: SwarmVersionDetail = {
  activated_at: null,
  activated_by: null,
  created_at: '',
  created_by: '',
  definition: {
    actions: [{ command: 'make', name: 'build', type: 'shell' }],
    github: { create_pull_request: false },
    name: 'Bump',
  },
  files: [{ content: 'Hi', hash: 'h', path: 'prompts/a.md' }],
  pushes_default_branch: true,
  size: 0,
  source_commit_sha: null,
  source_path: null,
  source_tree_sha: null,
  state: 'draft',
  updated_at: '2026-12-01T00:00:00Z',
  version: 1,
}

const SCHEMA = {
  $defs: {
    WorkflowCallableAction: {
      properties: {
        callable: { type: 'string' },
        name: { type: 'string' },
        type: { type: 'string' },
      },
    },
    WorkflowClaudeAction: {
      properties: {
        name: { type: 'string' },
        task_prompt: { type: 'string' },
        type: { type: 'string' },
      },
    },
    WorkflowShellAction: {
      properties: {
        command: { title: 'Command', type: 'string' },
        name: { type: 'string' },
        type: { type: 'string' },
      },
    },
  },
  properties: {
    actions: {
      items: {
        discriminator: {
          mapping: {
            callable: '#/$defs/WorkflowCallableAction',
            claude: '#/$defs/WorkflowClaudeAction',
            shell: '#/$defs/WorkflowShellAction',
          },
        },
      },
    },
  },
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

async function typeChannel(trigger: HTMLElement, value: string) {
  fireEvent.click(trigger)
  fireEvent.change(screen.getByPlaceholderText('Search...'), {
    target: { value },
  })
  fireEvent.click(await screen.findByText(`Use “${value}”`))
}

describe('SwarmEditor', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.user.organizations[0].permissions = [
      'agent:read',
      'swarm:read',
      'swarm:write',
    ]
    vi.mocked(endpoints.getSwarm).mockResolvedValue(SWARM)
    vi.mocked(endpoints.getSwarmVersion).mockResolvedValue(VERSION)
    vi.mocked(endpoints.getSwarmSchema).mockResolvedValue(SCHEMA)
    vi.mocked(endpoints.listAgents).mockResolvedValue([
      { id: 'agent-1', name: 'Bot', slug: 'bot' },
    ] as never)
    vi.mocked(endpoints.listTeams).mockResolvedValue([
      { name: 'Platform', slug: 'platform' },
    ] as never)
    vi.mocked(endpoints.getAgentPlatformConfig).mockResolvedValue({
      config: { allowed_marketplaces: ['tools'], default_plugins: [] },
    } as never)
  })

  it('shows validation errors at the action', async () => {
    vi.mocked(endpoints.saveSwarm).mockRejectedValue(
      new ApiError(422, 'Unprocessable', {
        detail: {
          error: 'invalid_definition',
          errors: ['actions.0.command: Field required'],
        },
      }),
    )
    renderAt('/agents/swarms/bump/edit')
    fireEvent.change(await screen.findByLabelText(/Name/), {
      target: { value: 'Bump 2' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save draft' }))

    await waitFor(() =>
      expect(endpoints.saveSwarm).toHaveBeenCalledWith(
        'acme',
        'bump',
        expect.objectContaining({
          agent: 'bot',
          files: { 'prompts/a.md': 'Hi' },
          name: 'Bump 2',
          owner_team: 'platform',
        }),
      ),
    )
    fireEvent.click(screen.getByRole('button', { name: /Actions/ }))
    fireEvent.click(screen.getByRole('button', { name: /build/ }))
    expect(
      await screen.findByText('actions.0.command: Field required'),
    ).toBeInTheDocument()
    // The type fields come from the model of the discriminator.
    expect(screen.getByLabelText(/command/i)).toHaveValue('make')
  })

  it('saves the Slack notice settings', async () => {
    vi.mocked(endpoints.saveSwarm).mockResolvedValue(SWARM)
    renderAt('/agents/swarms/bump/edit')
    await typeChannel(
      await screen.findByLabelText('Slack channel'),
      '#bump-runs',
    )
    fireEvent.click(screen.getByRole('switch'))
    expect(screen.getByLabelText('Slack channel')).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Save draft' }))
    await waitFor(() =>
      expect(endpoints.saveSwarm).toHaveBeenCalledWith(
        'acme',
        'bump',
        expect.objectContaining({
          slack_channel: 'bump-runs',
          slack_notify: false,
        }),
      ),
    )
  })

  it('picks a claude prompt from the files', async () => {
    vi.mocked(endpoints.getSwarmVersion).mockResolvedValue({
      ...VERSION,
      definition: {
        ...VERSION.definition,
        actions: [
          { name: 'ask', task_prompt: 'Analyze this project', type: 'claude' },
        ],
      },
    })
    vi.mocked(endpoints.saveSwarm).mockResolvedValue(SWARM)
    renderAt('/agents/swarms/bump/edit')
    fireEvent.click(await screen.findByRole('button', { name: /Actions/ }))
    fireEvent.click(await screen.findByRole('button', { name: /ask/ }))
    const select = screen.getByLabelText(/Task prompt/)
    // A value that names no file still shows.
    expect(select).toHaveValue('Analyze this project')
    expect(
      screen.getAllByText('The path of a file of the swarm (Files)'),
    ).toHaveLength(3)
    fireEvent.change(select, { target: { value: 'prompts/a.md' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save draft' }))
    await waitFor(() =>
      expect(endpoints.saveSwarm).toHaveBeenCalledWith(
        'acme',
        'bump',
        expect.objectContaining({
          definition: expect.objectContaining({
            actions: [
              { name: 'ask', task_prompt: 'prompts/a.md', type: 'claude' },
            ],
          }),
        }),
      ),
    )
  })

  it('blocks activation that pushes without the permission', async () => {
    renderAt('/agents/swarms/bump/edit')
    fireEvent.click(await screen.findByRole('button', { name: 'Activate' }))
    expect(
      await screen.findByText(/runs shell commands or Python callables/),
    ).toBeInTheDocument()
    expect(
      screen.getByText(/You need the swarm:push_default_branch permission/),
    ).toBeInTheDocument()
    const buttons = screen.getAllByRole('button', { name: 'Activate' })
    expect(buttons[buttons.length - 1]).toBeDisabled()
  })

  it('confirms a push to the default branch', async () => {
    auth.user.organizations[0].permissions.push('swarm:push_default_branch')
    vi.mocked(endpoints.activateSwarm).mockResolvedValue(SWARM)
    renderAt('/agents/swarms/bump/edit')
    fireEvent.click(await screen.findByRole('button', { name: 'Activate' }))
    fireEvent.click(await screen.findByRole('checkbox'))
    const buttons = screen.getAllByRole('button', { name: 'Activate' })
    fireEvent.click(buttons[buttons.length - 1])
    await waitFor(() =>
      expect(endpoints.activateSwarm).toHaveBeenCalledWith(
        'acme',
        'bump',
        1,
        '2026-12-01T00:00:00Z',
      ),
    )
  })

  it('reloads the draft when it changed after the review', async () => {
    auth.user.organizations[0].permissions.push('swarm:push_default_branch')
    vi.mocked(endpoints.activateSwarm).mockRejectedValue(
      new ApiError(409, 'Conflict', {
        detail: { error: 'draft_changed', message: 'changed' },
      }),
    )
    renderAt('/agents/swarms/bump/edit')
    fireEvent.click(await screen.findByRole('button', { name: 'Activate' }))
    fireEvent.click(await screen.findByRole('checkbox'))
    const loads = vi.mocked(endpoints.getSwarmVersion).mock.calls.length
    const buttons = screen.getAllByRole('button', { name: 'Activate' })
    fireEvent.click(buttons[buttons.length - 1])
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'The draft changed. Review it again.',
      ),
    )
    await waitFor(() =>
      expect(
        vi.mocked(endpoints.getSwarmVersion).mock.calls.length,
      ).toBeGreaterThan(loads),
    )
    // The reloaded draft needs the confirmation again.
    expect(screen.getByRole('checkbox')).not.toBeChecked()
  })

  it('is read-only for a sourced swarm', async () => {
    vi.mocked(endpoints.getSwarm).mockResolvedValue({
      ...SWARM,
      origin: 'platform-swarms',
    })
    renderAt('/agents/swarms/bump/edit')
    expect(await screen.findByText(/It is read-only here/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save draft' })).toBeNull()
    expect(screen.getByLabelText(/Name/)).toBeDisabled()
  })

  it('saves the Slack settings of a sourced swarm', async () => {
    const sourced = { ...SWARM, origin: 'platform-swarms' }
    vi.mocked(endpoints.getSwarm).mockResolvedValue(sourced)
    vi.mocked(endpoints.setSwarmSlack).mockResolvedValue({
      ...sourced,
      slack_channel: 'runs',
    })
    renderAt('/agents/swarms/bump/edit')
    const channel = await screen.findByLabelText('Slack channel')
    expect(channel).toBeEnabled()
    expect(screen.getByLabelText(/Name/)).toBeDisabled()
    await typeChannel(channel, '#runs')
    fireEvent.click(screen.getByRole('button', { name: 'Save Slack settings' }))
    await waitFor(() =>
      expect(endpoints.setSwarmSlack).toHaveBeenCalledWith('acme', 'bump', {
        slack_channel: 'runs',
        slack_notify: true,
      }),
    )
  })
})
