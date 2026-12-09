import { describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { render, screen } from '@/test/utils'

import { ProjectsGraphReport } from '../ProjectsGraphReport'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ getProjectsGraph: vi.fn() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/LazyProjectsGraphCanvas', () => ({
  LazyProjectsGraphCanvas: ({
    edges,
    projects,
  }: {
    edges: { id: string }[]
    projects: { id: string }[]
  }) => (
    <div data-testid="canvas">
      {projects.map((p) => p.id).join(',')}|{edges.map((e) => e.id).join(',')}
    </div>
  ),
}))

describe('ProjectsGraphReport', () => {
  it('renders the graph from one organization request', async () => {
    vi.mocked(endpoints.getProjectsGraph).mockResolvedValue({
      edges: [{ source: 'a', target: 'b' }],
      nodes: [
        { id: 'a', name: 'A', project_types: [] },
        { id: 'b', name: 'B', project_types: [] },
      ],
    })
    render(<ProjectsGraphReport />)
    expect(await screen.findByTestId('canvas')).toHaveTextContent('a,b|a->b')
    expect(endpoints.getProjectsGraph).toHaveBeenCalledTimes(1)
    expect(vi.mocked(endpoints.getProjectsGraph).mock.calls[0][0]).toBe('acme')
  })
})
