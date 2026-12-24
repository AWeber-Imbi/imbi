import { fireEvent, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as errorsApi from '@/api/errors'
import { render, screen } from '@/test/utils'

import { ErrorsPage } from '../ErrorsPage'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/errors', () => ({ listOrgErrors: vi.fn() }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/ZonePage', () => ({
  ZonePage: ({ children }: { children: React.ReactNode }) => children,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useOrgResources', () => ({
  useEnvironments: () => ({
    data: [{ name: 'Production', slug: 'production' }],
    isPending: false,
  }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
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

const row = (name: string, events: number) => ({
  events,
  id: name,
  project_id: name,
  project_name: name,
  project_slug: name,
  started_after_deploy: false,
  status: 'unresolved' as const,
  team_name: `${name} team`,
  title: `Boom in ${name}`,
  trend: [],
  url: 'https://sentry.example.com/1',
})

const project = (name: string, errors: number) => ({
  counts: { posthog: { errors: 7, events: 7 }, sentry: { errors, events: 1 } },
  name,
  project_id: name,
  slug: name,
  team_name: `${name} team`,
})

beforeEach(() => {
  window.history.replaceState({}, '', '/errors')
  vi.mocked(errorsApi.listOrgErrors).mockResolvedValue({
    failed: [
      { name: 'Web', project_id: 'w', reason: 'timeout', source: 'sentry' },
    ],
    projects: [project('alpha', 2), project('beta', 3)],
    rows: [row('alpha', 9), row('beta', 4)],
    source: 'sentry',
    sources: [
      { name: 'Sentry', provider: 'sentry', slug: 'sentry' },
      { name: 'PostHog', provider: 'posthog', slug: 'posthog' },
    ],
    unconnected: [
      {
        name: 'gamma',
        project_id: 'gamma',
        slug: 'gamma',
        team_name: 'gamma team',
      },
    ],
  })
})

describe('ErrorsPage', () => {
  it('sorts, filters and opens a row from the URL', async () => {
    window.history.replaceState(
      {},
      '',
      '/errors?sort=events&dir=asc&row=beta:all:beta',
    )
    render(<ErrorsPage />)
    await screen.findByText('Boom in alpha')
    expect(screen.getAllByText(/^Boom in/).map((e) => e.textContent)).toEqual([
      'Boom in beta',
      'Boom in alpha',
    ])
    expect(screen.getByRole('link', { name: 'Open error' })).toHaveAttribute(
      'href',
      '/projects/beta/beta/errors/sentry/all/beta',
    )
    screen.getByText('2 of 3 Sentry projects answered.')
    screen.getByRole('button', { name: 'Retry 1 project' })
    // The row names no environment: the list's one shows.
    screen.getByText('Production', { selector: 'div' })
    // The counts of one provider only: 2 + 3, without the 14 of PostHog.
    screen.getByText('5')
    fireEvent.click(
      screen.getByRole('button', { name: 'Boom in alpha in alpha' }),
    )
    await waitFor(() => expect(window.location.search).toContain('row=alpha'))
  })

  it('shows the projects view with the team filter of the URL', async () => {
    window.history.replaceState({}, '', '/errors?view=projects&team=beta+team')
    render(<ErrorsPage />)
    await screen.findByRole('link', { name: 'beta' })
    expect(screen.queryByRole('link', { name: 'alpha' })).toBeNull()
    screen.getByRole('button', { name: 'Sentry errors' })
    screen.getByRole('button', { name: 'PostHog errors' })
  })

  it('shows the projects with no provider from the footer', async () => {
    render(<ErrorsPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Show them' }))
    await screen.findByRole('link', { name: 'gamma' })
    expect(window.location.search).toContain('unconnected=1')
    expect(screen.getAllByText('Not connected')).toHaveLength(4)
  })

  it('counts the failed projects instead of naming them all', async () => {
    vi.mocked(errorsApi.listOrgErrors).mockResolvedValue({
      failed: Array.from({ length: 6 }, (_, i) => ({
        name: `p${i}`,
        project_id: `p${i}`,
        reason: 'credentials',
        source: 'sentry',
      })),
      projects: [],
      rows: [],
      source: 'sentry',
      sources: [{ name: 'Sentry', provider: 'sentry', slug: 'sentry' }],
      unconnected: [],
    })
    render(<ErrorsPage />)
    await screen.findByText(/The API key is missing or rejected: 6 projects\./)
    // No answer, so no count of zero.
    expect(screen.getAllByText('—')).toHaveLength(4)
  })
})
