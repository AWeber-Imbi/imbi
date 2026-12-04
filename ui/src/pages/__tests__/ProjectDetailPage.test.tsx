import { useState } from 'react'

import { MemoryRouter, useNavigate } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { Project } from '@/types'

import { ProjectDetailPage } from '../ProjectDetailPage'

// Each mount gets a new number. A component that stays mounted keeps it.
let mounts = 0
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/ProjectDetail', () => ({
  ProjectDetail: ({ project }: { project: Project }) => {
    const [mount] = useState(() => ++mounts)
    return (
      <div data-testid="detail">
        {project.id}:{mount}
      </div>
    )
  },
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/Navigation', () => ({ Navigation: () => null }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'o' } }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAssistantChat', () => ({
  useAssistantPageContext: () => {},
}))

const A = 'aaaaaaaaaaaaaaaaaaaaa'
const B = 'bbbbbbbbbbbbbbbbbbbbb'

describe('ProjectDetailPage (UI-4)', () => {
  it('remounts ProjectDetail when it shows another cached project', () => {
    // Per-project hook state (for example the resync watchers) lives in
    // ProjectDetail. It must not carry over to another project.
    const qc = new QueryClient()
    for (const id of [A, B])
      qc.setQueryData(['project', 'o', id], { id, name: id, slug: id })
    let navigate!: ReturnType<typeof useNavigate>
    const Nav = () => {
      navigate = useNavigate()
      return null
    }
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={[`/projects/${B}/${B}`]}>
          <Nav />
          <ProjectDetailPage />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    const [beforeId, beforeMount] = screen
      .getByTestId('detail')
      .textContent!.split(':')
    act(() => navigate(`/projects/${A}/${A}`))
    const [afterId, afterMount] = screen
      .getByTestId('detail')
      .textContent!.split(':')
    expect([beforeId, afterId]).toEqual([B, A])
    expect(afterMount).not.toBe(beforeMount)
  })
})
