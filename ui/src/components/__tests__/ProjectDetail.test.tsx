import { describe, expect, it, vi } from 'vitest'

import {
  getProjectPullRequests,
  getProjectSchema,
  listProjectPlugins,
} from '@/api/endpoints'
import { render, screen, waitFor } from '@/test/utils'
import type { Project } from '@/types'

import { ProjectDetail } from '../ProjectDetail'

// Every request gets an empty list; the test sets the ones it needs.
// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) =>
  Object.fromEntries(
    Object.entries(await importOriginal<object>()).map(([name, value]) => [
      name,
      typeof value === 'function' ? vi.fn().mockResolvedValue([]) : value,
    ]),
  ),
)
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  hasPermission: () => true,
  useHasPermission: () => true,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useProjectDriftVerdicts', () => ({
  useProjectDriftVerdicts: () => ({ drift_pairs: [], release_drifted: true }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/project/ProjectPullRequestsTab', () => ({
  ProjectPullRequestsTab: () => null,
}))

const PROJECT = {
  delivery_mode: 'releasable',
  environments: [],
  id: 'p-1',
  name: 'Widget',
  project_types: [],
  slug: 'widget',
  team: { name: 'Core', organization: { slug: 'acme' }, slug: 'core' },
} as unknown as Project

describe('ProjectDetail tabs', () => {
  it('shows releases and pull requests in the main tab row', async () => {
    vi.mocked(getProjectSchema).mockResolvedValue({ sections: [] } as never)
    vi.mocked(listProjectPlugins).mockResolvedValue([
      { plugin_slug: 'github', plugin_type: 'deployment' },
      { plugin_slug: 'github', plugin_type: 'lifecycle' },
    ] as never)
    vi.mocked(getProjectPullRequests).mockResolvedValue({ total: 2 } as never)

    render(<ProjectDetail initialTab="pull-requests" project={PROJECT} />)

    await screen.findByRole('tab', { name: 'Pull Requests (2)' })
    await waitFor(() =>
      expect(screen.getAllByRole('tab').map((t) => t.textContent)).toEqual([
        'Overview',
        'Documents',
        'Graph',
        'Health',
        'Memory',
        'Operations',
        'Pull Requests (2)',
        'Releases',
      ]),
    )
    expect(
      screen.getByRole('tab', { name: /Releases.*Ready to ship/ }),
    ).toBeEnabled()
    // One tab in the group, so there is no second row.
    expect(
      screen.queryByRole('navigation', { name: 'Section' }),
    ).not.toBeInTheDocument()
  })
})
