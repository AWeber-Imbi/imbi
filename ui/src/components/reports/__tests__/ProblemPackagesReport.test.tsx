import { describe, expect, it, vi } from 'vitest'

import { getProblemPackages } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { ProblemPackagesReport } from '../ProblemPackagesReport'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ getProblemPackages: vi.fn() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { is_admin: false, permissions: [] } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/packages/useComponentGovernance', () => ({
  useComponentGovernance: () => ({ addNote: vi.fn(), isPending: false }),
}))

const row = (project: string, team: string) => ({
  advisories: [],
  component_release_id: `cr-${project}`,
  ecosystem: 'pypi',
  environments: [],
  note_count: 0,
  project_id: project,
  project_name: project,
  project_types: [],
  purl_name: 'pkg:pypi/requests',
  status: 'deprecated',
  status_inherited: false,
  team,
  version: '1.0.0',
})

describe('ProblemPackagesReport', () => {
  it('narrows the findings by the Team header filter', async () => {
    vi.mocked(getProblemPackages).mockResolvedValue({
      rows: [row('Billing', 'Payments'), row('Search', 'Discovery')],
      truncated: false,
    } as unknown as Awaited<ReturnType<typeof getProblemPackages>>)
    render(<ProblemPackagesReport />)
    await screen.findByText('Search')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by team' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Discovery'),
    )
    await waitFor(() =>
      expect(screen.queryByText('Billing')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Search')).toBeInTheDocument()
  })
})
