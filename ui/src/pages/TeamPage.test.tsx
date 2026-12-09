import { Route, Routes } from 'react-router-dom'

import { describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { TeamPage } from './TeamPage'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ getProjectsSlim: vi.fn() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/Navigation', () => ({ Navigation: () => null }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, isAdmin: false }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({ useHasPermission: () => false }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/agents/agentQueries', () => ({
  useAgentUsage: () => ({ data: { agents: [] } }),
}))

const state = vi.hoisted(() => ({ loading: false }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/teams/teamData', () => ({
  useTeamMembers: () => ({
    data: [{ display_name: 'Ann', email: 'ann@example.com' }],
    error: null,
  }),
  useTeamStats: () => ({
    agents: [
      {
        enabled: true,
        id: 'a1',
        name: 'Linter',
        slug: 'linter',
        starred: false,
        team: { slug: 'dba' },
      },
      {
        enabled: false,
        id: 'a2',
        name: 'Pruner',
        slug: 'pruner',
        starred: false,
        team: { slug: 'dba' },
      },
    ],
    error: null,
    isLoading: state.loading,
    prCounts: undefined,
    stats: new Map(),
    teams: [{ name: 'DBA', slug: 'dba' }],
  }),
}))

const project = (id: string, name: string, type: string) => ({
  archived: false,
  current_releases: {},
  id,
  name,
  project_types: [{ name: type, slug: type.toLowerCase() }],
  score: 50,
  slug: id,
  starred: false,
  team: { name: 'DBA', slug: 'dba' },
})

async function pick(label: string, option: string) {
  fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
  fireEvent.click(within(await screen.findByRole('dialog')).getByText(option))
}

function renderAt(path: string) {
  vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
    project('p1', 'Billing', 'Database'),
    project('p2', 'Search', 'Service'),
  ] as unknown as Awaited<ReturnType<typeof endpoints.getProjectsSlim>>)
  window.history.pushState({}, '', path)
  return render(
    <Routes>
      <Route element={<TeamPage />} path="/teams/:slug/:tab?" />
    </Routes>,
  )
}

describe('TeamPage lists', () => {
  it('narrows the projects by the Type header filter', async () => {
    renderAt('/teams/dba/projects')
    await screen.findByText('Search')
    await pick('Type', 'Service')
    await waitFor(() =>
      expect(screen.queryByText('Billing')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Search')).toBeInTheDocument()
  })

  it('narrows the agents by the Status header filter', async () => {
    renderAt('/teams/dba/agents')
    await screen.findByText('Pruner')
    await pick('Status', 'Disabled')
    await waitFor(() =>
      expect(screen.queryByText('Linter')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Pruner')).toBeInTheDocument()
  })

  it('shows a projects request failure, not an empty team', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockRejectedValue(new Error('boom'))
    window.history.pushState({}, '', '/teams/dba/projects')
    render(
      <Routes>
        <Route element={<TeamPage />} path="/teams/:slug/:tab?" />
      </Routes>,
    )
    expect(
      await screen.findByText('Failed to load projects'),
    ).toBeInTheDocument()
  })

  it('sorts the projects by name', async () => {
    renderAt('/teams/dba/projects')
    await screen.findByText('Search')
    const names = () =>
      screen
        .getAllByRole('row')
        .slice(1)
        .map((r) => within(r).getAllByRole('cell')[0].textContent)
    expect(names()).toEqual(['Billing', 'Search'])
    fireEvent.click(screen.getByRole('button', { name: /^Project/ }))
    await waitFor(() => expect(names()).toEqual(['Search', 'Billing']))
  })

  it.each([
    ['projects', 'Type', '["type"]'],
    ['members', 'Email', '["email"]'],
    ['agents', 'Status', '["status"]'],
  ])(
    'hides a %s column from the column picker and remembers it',
    async (tab, column, stored) => {
      renderAt(`/teams/dba/${tab}`)
      fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
        button: 0,
        ctrlKey: false,
      })
      fireEvent.click(
        await screen.findByRole('menuitemcheckbox', { name: column }),
      )
      await waitFor(() =>
        expect(
          screen.queryByRole('columnheader', { name: new RegExp(column) }),
        ).not.toBeInTheDocument(),
      )
      expect(localStorage.setItem).toHaveBeenCalledWith(
        `columns.team-${tab}`,
        stored,
      )
    },
  )

  it('shows skeletons, not the slug, while the team loads', () => {
    state.loading = true
    try {
      renderAt('/teams/dba')
      expect(
        screen.queryByRole('heading', { level: 1 }),
      ).not.toBeInTheDocument()
      expect(screen.queryByText('dba')).not.toBeInTheDocument()
      expect(document.querySelector('[aria-busy]')).not.toBeNull()
    } finally {
      state.loading = false
    }
  })
})
