import { Route, Routes } from 'react-router-dom'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '@/api/swarmSources'
import { fireEvent, render, screen } from '@/test/utils'

import { treeUrl } from '../SourcedSwarm'
import { SwarmSourcesPage } from '../SwarmSourcesPage'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/swarmSources', async (original) => ({
  ...(await original<typeof api>()),
  getSwarmSource: vi.fn(),
  listSwarmSources: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      is_admin: true,
      organizations: [{ organization_slug: 'acme', permissions: [] }],
    },
  }),
}))

const SOURCE: api.SwarmSourceDetail = {
  agent_id: 'a1',
  attempted_at: '2026-12-01T00:00:00Z',
  created_at: '2026-12-01T00:00:00Z',
  created_by: 'dev@example.com',
  directories: [
    {
      errors: [],
      path: 'swarms/bump',
      result: 'new',
      slug: 'bump',
      tree_sha: 't1',
      version: 1,
    },
    {
      errors: ['workflow.toml: name: Field required'],
      path: 'swarms/broken',
      slug: 'broken',
      tree_sha: 't2',
    },
  ],
  head_sha: 'abcdef1234567890',
  id: '00000000-0000-0000-0000-000000000001',
  name: 'Acme swarms',
  owner_team: null,
  path: 'swarms',
  ref: null,
  repository_url: 'https://github.com/acme/swarms',
  slug: 'acme',
  swarm_count: 1,
  swarms: [{ name: 'Bump', slug: 'bump' }],
  sync_error: 'GitHub is down',
  synced_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
}

function renderAt(path: string) {
  window.history.pushState({}, '', path)
  return render(
    <Routes>
      <Route
        element={<SwarmSourcesPage />}
        path="/settings/organization/swarm-sources/:slug?/:action?/:tab?"
      />
    </Routes>,
  )
}

describe('SwarmSourcesPage', () => {
  beforeEach(() => {
    vi.mocked(api.listSwarmSources).mockResolvedValue([SOURCE])
    vi.mocked(api.getSwarmSource).mockResolvedValue(SOURCE)
  })

  it('lists the sources with their sync state', async () => {
    renderAt('/settings/organization/swarm-sources')
    expect(await screen.findByText('Acme swarms')).toBeInTheDocument()
    expect(screen.getByText('sync failed')).toBeInTheDocument()
    expect(screen.getByText('abcdef1')).toBeInTheDocument()
  })

  it('filters sources by the State header facet', async () => {
    vi.mocked(api.listSwarmSources).mockResolvedValue([
      SOURCE,
      { ...SOURCE, name: 'Other swarms', slug: 'other', sync_error: null },
    ])
    renderAt('/settings/organization/swarm-sources')
    await screen.findByText('Other swarms')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by State' }))
    fireEvent.click(
      await screen.findByRole('checkbox', { name: /sync failed/ }),
    )
    expect(screen.getByText('Acme swarms')).toBeInTheDocument()
    expect(screen.queryByText('Other swarms')).not.toBeInTheDocument()
  })

  it('hides a column from the column picker', async () => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    renderAt('/settings/organization/swarm-sources')
    await screen.findByText('Acme swarms')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'SHA' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-swarm-sources',
      '["sha"]',
    )
  })

  it('keeps a failed sync apart from a definition that is not valid', async () => {
    renderAt('/settings/organization/swarm-sources/acme')
    expect(await screen.findByText('The last sync failed')).toBeInTheDocument()
    expect(
      screen.getByText('The last good commit, abcdef1, stays in use.'),
    ).toBeInTheDocument()
    expect(screen.getByText('not valid')).toBeInTheDocument()
    expect(
      screen.getByText('workflow.toml: name: Field required'),
    ).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'bump' })).toHaveAttribute(
      'href',
      '/settings/organization/swarm-sources/acme/swarms/bump',
    )
  })
})

describe('treeUrl', () => {
  it('links a github.com directory at its commit', () => {
    expect(treeUrl('https://github.com/acme/swarms.git', 'abc', 'x/y')).toBe(
      'https://github.com/acme/swarms/tree/abc/x/y',
    )
    expect(treeUrl('https://git.example.com/a/b', 'abc', 'x')).toBe(
      'https://git.example.com/a/b',
    )
  })
})
