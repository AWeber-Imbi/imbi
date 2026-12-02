import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { AddSourceDialog } from '../AddSourceDialog'

const auth = vi.hoisted(() => ({ permissions: [] as string[] }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (original) => ({
  ...(await original<typeof endpoints>()),
  listAgents: vi.fn(),
  listTeams: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: auth.permissions },
      ],
    },
  }),
}))

describe('AddSourceDialog', () => {
  beforeEach(() => {
    vi.mocked(endpoints.listAgents).mockReset()
    vi.mocked(endpoints.listAgents).mockResolvedValue([])
    vi.mocked(endpoints.listTeams).mockReset()
    vi.mocked(endpoints.listTeams).mockResolvedValue([])
  })

  it('disables the agent field without agent:read', async () => {
    auth.permissions = ['swarm_source:write']
    render(<AddSourceDialog onClose={() => {}} orgSlug="acme" />)
    expect(screen.getByRole('combobox', { name: 'Agent' })).toBeDisabled()
    expect(
      screen.getByText('This needs the agent:read permission'),
    ).toBeInTheDocument()
    await waitFor(() => expect(endpoints.listTeams).toHaveBeenCalled())
    expect(endpoints.listAgents).not.toHaveBeenCalled()
  })

  it('loads the agents with agent:read', async () => {
    auth.permissions = ['swarm_source:write', 'agent:read']
    render(<AddSourceDialog onClose={() => {}} orgSlug="acme" />)
    expect(screen.getByRole('combobox', { name: 'Agent' })).toBeEnabled()
    expect(
      screen.queryByText('This needs the agent:read permission'),
    ).not.toBeInTheDocument()
    await waitFor(() => expect(endpoints.listAgents).toHaveBeenCalled())
  })

  it('shows a failed lookup and retries it', async () => {
    auth.permissions = ['swarm_source:write']
    vi.mocked(endpoints.listTeams).mockRejectedValueOnce(new Error('down'))
    render(<AddSourceDialog onClose={() => {}} orgSlug="acme" />)
    expect(await screen.findByText(/Cannot load the teams/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() =>
      expect(screen.queryByText(/Cannot load the teams/)).toBeNull(),
    )
    expect(endpoints.listTeams).toHaveBeenCalledTimes(2)
  })
})
