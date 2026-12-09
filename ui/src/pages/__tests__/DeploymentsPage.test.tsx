import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { DeploymentsPage } from '../DeploymentsPage'

// The tab bodies are not under test.
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/deployments/DeliveryPipeline', () => ({
  DeliveryPipeline: () => <p>Pipeline body</p>,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/reports/MergedNotDeployedReport', () => ({
  MergedNotDeployedReport: () => <p>Waiting body</p>,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/api/pullRequestCounts', async () => {
  // The hook calls the fetcher inside its own module, so mock both: the
  // hook reads the cache through the mocked fetcher.
  const { useQuery } = await import('@tanstack/react-query')
  const getPullRequestCounts = vi.fn(() => new Promise(() => {}))
  return {
    getPullRequestCounts,
    usePullRequestCounts: (orgSlug: string, enabled = true) =>
      useQuery({
        enabled,
        queryFn: () => getPullRequestCounts(),
        queryKey: ['pullRequestCounts', orgSlug],
      }),
  }
})
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({
    can: () => true,
    hasLogSources: false,
    isAdmin: false,
  }),
}))

function renderAt(path: string) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            element={
              <>
                <DeploymentsPage />
                <Where />
              </>
            }
            path="/deployments/:tab?"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function Where() {
  const { pathname, search } = useLocation()
  return <output>{pathname + search}</output>
}

describe('DeploymentsPage', () => {
  it('opens Waiting to ship by default, as the first tab', () => {
    renderAt('/deployments?author=@me')
    expect(screen.getByText('Waiting body')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent(
      '/deployments?author=@me',
    )
    const tabs = within(
      screen.getByRole('navigation', { name: 'Page sections' }),
    )
      .getAllByRole('link')
      .map((a) => a.textContent)
    expect(tabs.indexOf('Waiting to ship')).toBeLessThan(
      tabs.indexOf('Pipeline'),
    )
  })

  it.each(['status=deploying', 'team=pse', 'type=api'])(
    'sends an old Pipeline link with %s to the Pipeline tab',
    (query) => {
      renderAt(`/deployments?${query}`)
      expect(screen.getByText('Pipeline body')).toBeInTheDocument()
      expect(screen.getByRole('status')).toHaveTextContent(
        `/deployments/pipeline?${query}`,
      )
    },
  )
})
