import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Environment, LogSourceResponse } from '@/types'

import { LogsPage } from './LogsPage'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getOrgLogsHistogram: vi.fn(),
  listEnvironments: vi.fn(),
  listOrgLogSources: vi.fn(),
  searchOrgLogs: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/Navigation', () => ({ Navigation: () => null }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({
    can: () => true,
    hasLogSources: true,
    isAdmin: false,
  }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

const permission = vi.hoisted(() => ({ granted: true }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: () => permission.granted,
}))

const logzio: LogSourceResponse = {
  default_environments: ['production'],
  name: 'Logz.io',
  plugin: 'logzio',
  query_help: 'A Lucene query.',
  slug: 'logzio',
  supports_histogram: true,
}

const cloudwatch: LogSourceResponse = {
  default_environments: ['staging'],
  name: 'CloudWatch',
  plugin: 'aws',
  query_help: 'A Logs Insights filter expression.',
  slug: 'cloudwatch',
  supports_histogram: false,
}

const environments = [
  { name: 'Staging', slug: 'staging', sort_order: 1 },
  { name: 'Production', slug: 'production', sort_order: 2 },
] as Environment[]

describe('LogsPage', () => {
  beforeEach(() => {
    permission.granted = true
    window.history.pushState({}, '', '/logs')
    vi.mocked(endpoints.listOrgLogSources).mockResolvedValue([logzio])
    vi.mocked(endpoints.listEnvironments).mockResolvedValue(environments)
    vi.mocked(endpoints.getOrgLogsHistogram).mockResolvedValue([])
    vi.mocked(endpoints.searchOrgLogs).mockResolvedValue({
      entries: [
        {
          level: 'INFO',
          message: 'hello',
          raw: { environment: 'production' },
          service: 'kong',
          timestamp: '2026-12-02T11:59:00.000Z',
        },
      ],
      next_cursor: null,
      total: 1,
    })
  })

  afterEach(() => {
    vi.clearAllMocks()
  })

  it('is not available without logs:read', async () => {
    permission.granted = false
    render(<LogsPage />)
    expect(
      await screen.findByText('Log search is not available'),
    ).toBeInTheDocument()
    expect(endpoints.listOrgLogSources).not.toHaveBeenCalled()
    expect(endpoints.searchOrgLogs).not.toHaveBeenCalled()
  })

  it('is not available with no sources', async () => {
    vi.mocked(endpoints.listOrgLogSources).mockResolvedValue([])
    render(<LogsPage />)
    expect(
      await screen.findByText('Log search is not available'),
    ).toBeInTheDocument()
    expect(endpoints.searchOrgLogs).not.toHaveBeenCalled()
  })

  it('sends the native query from the URL and from the query box', async () => {
    window.history.pushState({}, '', '/logs?q=status%3A500')
    render(<LogsPage />)
    expect(await screen.findByText('hello')).toBeInTheDocument()
    // The service column shows the service that the plugin set.
    expect(screen.getByText('Service')).toBeInTheDocument()
    expect(screen.getByText('kong')).toBeInTheDocument()
    await waitFor(() =>
      expect(endpoints.searchOrgLogs).toHaveBeenLastCalledWith(
        'acme',
        expect.objectContaining({
          environment: ['production'],
          query: 'status:500',
          source: 'logzio',
        }),
        expect.any(AbortSignal),
      ),
    )
    // The help text of the selected source.
    expect(screen.getByText('A Lucene query.')).toBeInTheDocument()

    const box = screen.getByPlaceholderText(/Native query/)
    fireEvent.change(box, { target: { value: 'trace_id:abc' } })
    fireEvent.keyDown(box, { key: 'Enter' })
    await waitFor(() =>
      expect(endpoints.searchOrgLogs).toHaveBeenLastCalledWith(
        'acme',
        expect.objectContaining({ query: 'trace_id:abc' }),
        expect.any(AbortSignal),
      ),
    )
    expect(window.location.search).toContain('q=trace_id%3Aabc')

    // A draft that is not sent does not go in the link.
    fireEvent.change(box, { target: { value: 'draft' } })
    expect(window.location.search).toContain('q=trace_id%3Aabc')
    expect(window.location.search).not.toContain('draft')
  })

  it('shows a retry when the environments do not load', async () => {
    vi.mocked(endpoints.listEnvironments).mockRejectedValue(new Error('down'))
    render(<LogsPage />)
    expect(
      await screen.findByText('Could not load the environments', undefined, {
        timeout: 10_000,
      }),
    ).toBeInTheDocument()
    vi.mocked(endpoints.listEnvironments).mockResolvedValue(environments)
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('hello')).toBeInTheDocument()
  })

  it('shows the message of a 400 inline', async () => {
    vi.mocked(endpoints.searchOrgLogs).mockRejectedValue(
      new ApiError(400, 'Bad Request', {
        detail: 'Unquoted | is not allowed in the query',
      }),
    )
    render(<LogsPage />)
    expect(
      await screen.findByText('Unquoted | is not allowed in the query'),
    ).toBeInTheDocument()
    expect(screen.getByText('Failed to load logs')).toBeInTheDocument()
    // No retry for a 400.
    expect(endpoints.searchOrgLogs).toHaveBeenCalledTimes(1)
  })

  it('sends the default environments in the first requests', async () => {
    render(<LogsPage />)
    expect(await screen.findByText('hello')).toBeInTheDocument()
    await waitFor(() =>
      expect(endpoints.getOrgLogsHistogram).toHaveBeenCalled(),
    )
    for (const fetch of [
      endpoints.searchOrgLogs,
      endpoints.getOrgLogsHistogram,
    ]) {
      expect(vi.mocked(fetch).mock.calls[0][1]).toEqual(
        expect.objectContaining({ environment: ['production'] }),
      )
    }
  })

  it('switches between several sources', async () => {
    vi.mocked(endpoints.listOrgLogSources).mockResolvedValue([
      logzio,
      cloudwatch,
    ])
    render(<LogsPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'CloudWatch' }))
    await waitFor(() =>
      expect(endpoints.searchOrgLogs).toHaveBeenLastCalledWith(
        'acme',
        expect.objectContaining({ source: 'cloudwatch' }),
        expect.any(AbortSignal),
      ),
    )
    expect(
      screen.getByText('A Logs Insights filter expression.'),
    ).toBeInTheDocument()
    expect(screen.queryByText('A Lucene query.')).not.toBeInTheDocument()
  })
})
