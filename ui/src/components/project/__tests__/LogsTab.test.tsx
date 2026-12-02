import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { render, screen, waitFor } from '@/test/utils'
import type { Environment, PluginAssignmentResponse } from '@/types'

import { LogsTab } from '../LogsTab'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getProjectLogsHistogram: vi.fn(),
  listProjectPlugins: vi.fn(),
  searchProjectLogs: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

const NOW = new Date('2026-12-02T12:00:00.000Z')

const assignment = {
  default: true,
  label: 'Logz.io',
  options: { default_environments: 'production' },
  plugin_id: 'plugin-1',
  plugin_slug: 'logzio',
  plugin_type: 'logs',
  source: 'project',
  supports_histogram: true,
  supports_history: false,
} as PluginAssignmentResponse

const environments = [
  { name: 'Staging', slug: 'staging', sort_order: 1 },
  { name: 'Production', slug: 'production', sort_order: 2 },
] as Environment[]

describe('LogsTab', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(NOW)
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([assignment])
    vi.mocked(endpoints.searchProjectLogs).mockResolvedValue({
      entries: [
        {
          level: 'ERROR',
          message: 'boom',
          raw: { environment: 'production', service: 'api' },
          timestamp: '2026-12-02T11:59:00.000Z',
        },
      ],
      next_cursor: null,
      total: 1,
    })
    vi.mocked(endpoints.getProjectLogsHistogram).mockResolvedValue([])
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.clearAllMocks()
  })

  it('sends the project log requests', async () => {
    render(
      <LogsTab environments={environments} orgSlug="acme" projectId="proj-1" />,
    )
    expect(await screen.findByText('boom')).toBeInTheDocument()
    await waitFor(() =>
      expect(endpoints.searchProjectLogs).toHaveBeenLastCalledWith(
        'acme',
        'proj-1',
        {
          cursor: undefined,
          end_time: '2026-12-02T12:00:00.000Z',
          environment: ['production'],
          filter: undefined,
          limit: 100,
          source: 'plugin-1',
          start_time: '2026-12-02T11:00:00.000Z',
        },
        expect.any(AbortSignal),
      ),
    )
    expect(endpoints.getProjectLogsHistogram).toHaveBeenLastCalledWith(
      'acme',
      'proj-1',
      {
        bucket_count: 60,
        end_time: '2026-12-02T12:00:00.000Z',
        environment: ['production'],
        filter: undefined,
        source: 'plugin-1',
        start_time: '2026-12-02T11:00:00.000Z',
      },
      expect.any(AbortSignal),
    )
    // The project tab has no service column.
    expect(screen.queryByText('Service')).not.toBeInTheDocument()
  })

  it('shows the empty state with no logs plugin', async () => {
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([])
    render(<LogsTab orgSlug="acme" projectId="proj-1" />)
    expect(
      await screen.findByText('No logs plugin configured'),
    ).toBeInTheDocument()
    expect(endpoints.searchProjectLogs).not.toHaveBeenCalled()
  })

  it('resets the environment selection on a project change', async () => {
    const { rerender } = render(
      <LogsTab environments={environments} orgSlug="acme" projectId="proj-1" />,
    )
    expect(await screen.findByText('boom')).toBeInTheDocument()
    rerender(
      <LogsTab
        environments={
          [
            { name: 'Development', slug: 'development', sort_order: 1 },
          ] as Environment[]
        }
        orgSlug="acme"
        projectId="proj-2"
      />,
    )
    await waitFor(() =>
      expect(endpoints.searchProjectLogs).toHaveBeenLastCalledWith(
        'acme',
        'proj-2',
        expect.objectContaining({ environment: ['development'] }),
        expect.any(AbortSignal),
      ),
    )
  })
})
