import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import {
  getInitiativeCoverage,
  listProjectTypes,
  listSwarms,
  patchInitiative,
} from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Initiative } from '@/types'

import { InitiativeTargets } from '../InitiativeTargets'

const held = vi.hoisted(() => ({ permissions: new Set<string>() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  getInitiativeCoverage: vi.fn(),
  listProjectTypes: vi.fn(),
  listSwarms: vi.fn(),
  patchInitiative: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) => held.permissions.has(name),
}))

const fleet = {
  id: 'i1',
  key: 'FLEET',
  status: 'active',
  target: { project_type: 'api' },
} as Initiative

const project = (id: string, state: 'done' | 'none' | 'open') => ({
  id,
  name: `Project ${id}`,
  slug: id,
  state,
})

beforeEach(() => {
  vi.clearAllMocks()
  window.history.replaceState({}, '', '/')
  held.permissions = new Set(['initiative:write', 'swarm:run'])
  vi.mocked(getInitiativeCoverage).mockResolvedValue({
    done: 1,
    projects: [
      project('a', 'done'),
      project('b', 'none'),
      project('c', 'open'),
    ],
    total: 3,
  })
  vi.mocked(listProjectTypes).mockResolvedValue([])
  vi.mocked(listSwarms).mockResolvedValue([])
})

describe('InitiativeTargets', () => {
  it('shows the covered projects that are done', async () => {
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    expect(await screen.findByText('1 of 3')).toBeInTheDocument()
    expect(screen.getByText('Project b')).toBeInTheDocument()
  })

  it('filters the projects by the state in the URL', async () => {
    window.history.replaceState({}, '', '/?state=none')
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    expect(await screen.findByText('Project b')).toBeInTheDocument()
    expect(screen.queryByText('Project a')).toBeNull()
  })

  it('clears the target', async () => {
    vi.mocked(patchInitiative).mockResolvedValue(fleet)
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    fireEvent.click(screen.getByRole('radio', { name: 'No target' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save target' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'FLEET', [
        { op: 'replace', path: '/target', value: null },
      ]),
    )
  })

  it('shows no coverage without a target', () => {
    render(
      <InitiativeTargets
        initiative={{ ...fleet, target: null }}
        orgSlug="acme"
      />,
    )
    expect(screen.queryByText('Done')).toBeNull()
    expect(getInitiativeCoverage).not.toHaveBeenCalled()
  })

  it('names swarm:read when the swarm list is refused', async () => {
    vi.mocked(listSwarms).mockRejectedValue(new ApiError(403, 'Forbidden'))
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    expect(
      await screen.findByText('A swarm run needs swarm:read.'),
    ).toBeInTheDocument()
  })
})
