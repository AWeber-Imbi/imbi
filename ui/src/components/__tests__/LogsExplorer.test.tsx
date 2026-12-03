import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { LogResultResponse } from '@/types'

import { LogsExplorer } from '../LogsExplorer'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

const NOW = new Date('2026-12-02T12:00:00.000Z')

function entry(message: string, level = 'ERROR', raw = {}) {
  return { level, message, raw, timestamp: '2026-12-02T11:59:00.000Z' }
}

function page(
  entries: LogResultResponse['entries'],
  next_cursor: null | string = null,
): LogResultResponse {
  return { entries, next_cursor, total: null }
}

const SOURCES = [
  { defaultEnvironments: [], id: 'src-1', label: 'Source' },
  { defaultEnvironments: [], id: 'src-2', label: 'Other' },
]

function explorer(
  fetchLogs: ReturnType<typeof vi.fn>,
  props: Partial<React.ComponentProps<typeof LogsExplorer>> = {},
) {
  return (
    <LogsExplorer
      environments={[]}
      fetchHistogram={vi.fn().mockResolvedValue([])}
      fetchLogs={fetchLogs}
      queryKey={['test-logs']}
      sources={[SOURCES[0]]}
      storageKey="imbi.logs.test"
      {...props}
    />
  )
}

function histogramProps(fetchHistogram: ReturnType<typeof vi.fn>) {
  return {
    fetchHistogram,
    sources: [{ ...SOURCES[0], supportsHistogram: true }],
  }
}

function renderExplorer(
  fetchLogs: ReturnType<typeof vi.fn>,
  props: Partial<React.ComponentProps<typeof LogsExplorer>> = {},
) {
  return render(explorer(fetchLogs, props))
}

describe('LogsExplorer', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(NOW)
    window.localStorage.clear()
    window.history.replaceState(null, '', '/')
    // The scroll sentinel is always in view.
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(
          private cb: (entries: { isIntersecting: boolean }[]) => void,
        ) {}
        disconnect() {}
        observe() {
          this.cb([{ isIntersecting: true }])
        }
      },
    )
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.clearAllMocks()
  })

  it('uses the relative range for a link with an invalid start', async () => {
    window.history.replaceState(null, '', '/?start=invalid')
    const fetchLogs = vi.fn().mockResolvedValue(page([entry('boom')]))
    renderExplorer(fetchLogs)
    expect(await screen.findByText('boom')).toBeInTheDocument()
    expect(fetchLogs).toHaveBeenLastCalledWith(
      expect.objectContaining({
        end_time: '2026-12-02T12:00:00.000Z',
        start_time: '2026-12-02T11:00:00.000Z',
      }),
      expect.any(AbortSignal),
    )
  })

  it('moves a relative range to now and starts at the first page on Refresh', async () => {
    const fetchLogs = vi.fn(async (params: { cursor?: string }) =>
      params.cursor
        ? page([entry('second page')])
        : page([entry('first page')], 'c2'),
    )
    renderExplorer(fetchLogs)
    expect(await screen.findByText('second page')).toBeInTheDocument()
    const refresh = screen.getByRole('button', { name: 'Refresh' })
    await waitFor(() => expect(refresh).toBeEnabled())

    vi.setSystemTime(new Date('2026-12-02T12:10:00.000Z'))
    fetchLogs.mockClear()
    fireEvent.click(refresh)

    await waitFor(() =>
      expect(fetchLogs).toHaveBeenCalledWith(
        expect.objectContaining({
          cursor: undefined,
          end_time: '2026-12-02T12:10:00.000Z',
          start_time: '2026-12-02T11:10:00.000Z',
        }),
        expect.any(AbortSignal),
      ),
    )
    // No request uses the old window or the old cursor.
    for (const [params] of fetchLogs.mock.calls) {
      expect(params.end_time).toBe('2026-12-02T12:10:00.000Z')
    }
    expect(fetchLogs.mock.calls[0][0].cursor).toBeUndefined()
  })

  it('loads later pages when the filters hide a whole page', async () => {
    const fetchLogs = vi.fn(async (params: { cursor?: string }) =>
      params.cursor
        ? page([entry('found it')])
        : page([entry('hidden debug', 'DEBUG')], 'c2'),
    )
    renderExplorer(fetchLogs)
    expect(await screen.findByText('found it')).toBeInTheDocument()
    expect(screen.queryByText('hidden debug')).not.toBeInTheDocument()
  })

  it('renders an entry whose raw.source is an object', async () => {
    const fetchLogs = vi.fn().mockResolvedValue(
      page([
        entry('hello', 'ERROR', {
          logger: 'app.worker',
          source: { host: 'web-1' },
        }),
      ]),
    )
    renderExplorer(fetchLogs)
    expect(await screen.findByText('hello')).toBeInTheDocument()
    expect(screen.getByText('app.worker')).toBeInTheDocument()
  })

  it('puts the chosen source in the link and restores it', async () => {
    const fetchLogs = vi.fn().mockResolvedValue(page([entry('boom')]))
    const { unmount } = renderExplorer(fetchLogs, { sources: SOURCES })
    fireEvent.click(await screen.findByRole('button', { name: 'Other' }))
    await waitFor(() =>
      expect(new URLSearchParams(window.location.search).get('source')).toBe(
        'src-2',
      ),
    )
    unmount()
    fetchLogs.mockClear()
    renderExplorer(fetchLogs, { sources: SOURCES })
    await waitFor(() => expect(fetchLogs).toHaveBeenCalled())
    for (const [params] of fetchLogs.mock.calls) {
      expect(params.source).toBe('src-2')
    }
  })

  it('ignores a linked source that is not available', async () => {
    window.history.replaceState(null, '', '/?source=gone')
    const fetchLogs = vi.fn().mockResolvedValue(page([entry('boom')]))
    renderExplorer(fetchLogs, { sources: SOURCES })
    await waitFor(() => expect(fetchLogs).toHaveBeenCalled())
    expect(fetchLogs.mock.calls[0][0].source).toBe('src-1')
  })

  describe('environments at mount', () => {
    const ENVS = [
      { name: 'Staging', slug: 'staging', sort_order: 1 },
      { name: 'Production', slug: 'production', sort_order: 2 },
      { name: 'Testing', slug: 'testing', sort_order: 0 },
    ] as React.ComponentProps<typeof LogsExplorer>['environments']
    const ENV_SOURCES = [
      { defaultEnvironments: ['staging'], id: 'src-1', label: 'Source' },
      { defaultEnvironments: ['testing'], id: 'src-2', label: 'Other' },
    ]

    async function firstEnvironment(url: string) {
      window.history.replaceState(null, '', url)
      const fetchLogs = vi.fn().mockResolvedValue(page([entry('boom')]))
      renderExplorer(fetchLogs, {
        environments: ENVS,
        envsAtMount: true,
        sources: ENV_SOURCES,
      })
      await waitFor(() => expect(fetchLogs).toHaveBeenCalled())
      return fetchLogs.mock.calls[0][0].environment
    }

    it('uses the defaults of the linked source', async () => {
      expect(await firstEnvironment('/?source=src-2')).toEqual(['testing'])
    })

    it('uses the defaults of the first source for a missing link', async () => {
      expect(await firstEnvironment('/?source=gone')).toEqual(['staging'])
    })

    it('keeps a linked environment ahead of the source defaults', async () => {
      expect(await firstEnvironment('/?source=src-2&env=production')).toEqual([
        'production',
      ])
    })
  })

  it('does not send the cursor of one source to another', async () => {
    const fetchLogs = vi.fn(async (params: { cursor?: string }) =>
      params.cursor
        ? page([entry('second page')])
        : page([entry('first page')], 'c2'),
    )
    renderExplorer(fetchLogs, { sources: SOURCES })
    expect(await screen.findByText('second page')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Other' }))
    await waitFor(() =>
      expect(fetchLogs).toHaveBeenCalledWith(
        expect.objectContaining({ source: 'src-2' }),
        expect.any(AbortSignal),
      ),
    )
    for (const [params] of fetchLogs.mock.calls) {
      if (params.source === 'src-2') expect(params.cursor).toBeUndefined()
    }
  })

  it('does not show cached rows of an earlier time window', async () => {
    const client = new QueryClient()
    const fetchLogs = vi.fn().mockResolvedValue(page([entry('old window')]))
    // One client for both mounts, so the second mount sees the cache.
    const mount = () =>
      render(
        <QueryClientProvider client={client}>
          {explorer(fetchLogs)}
        </QueryClientProvider>,
      )
    const first = mount()
    expect(await screen.findByText('old window')).toBeInTheDocument()
    first.unmount()
    vi.setSystemTime(new Date('2026-12-02T12:10:00.000Z'))
    fetchLogs.mockReturnValue(new Promise(() => {}))
    mount()
    expect(screen.queryByText('old window')).not.toBeInTheDocument()
  })

  it('shows a histogram error with a retry instead of the skeleton', async () => {
    const fetchHistogram = vi
      .fn()
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValue([])
    renderExplorer(
      vi.fn().mockResolvedValue(page([entry('boom')])),
      histogramProps(fetchHistogram),
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(fetchHistogram).toHaveBeenCalledTimes(2))
    expect(await screen.findByText('events')).toBeInTheDocument()
  })

  it('keeps the histogram and shows a retry when a refetch fails', async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const fetchHistogram = vi
      .fn()
      .mockResolvedValueOnce([])
      .mockRejectedValue(new Error('down'))
    render(
      <QueryClientProvider client={client}>
        {explorer(
          vi.fn().mockResolvedValue(page([entry('boom')])),
          histogramProps(fetchHistogram),
        )}
      </QueryClientProvider>,
    )
    expect(await screen.findByText('events')).toBeInTheDocument()
    void client.refetchQueries()
    expect(
      await screen.findByText('The histogram did not load.'),
    ).toBeInTheDocument()
    expect(screen.getByText('events')).toBeInTheDocument()
  })

  it('keeps the loaded rows and retries a failed next page', async () => {
    let fail = true
    const fetchLogs = vi.fn(async (params: { cursor?: string }) => {
      if (!params.cursor) return page([entry('first page')], 'c2')
      if (fail) throw new ApiError(400, 'Bad Request', { detail: 'nope' })
      return page([entry('second page')])
    })
    renderExplorer(fetchLogs, { showQuery: true })
    const retry = await screen.findByRole('button', { name: 'Try again' })
    expect(screen.getByText('first page')).toBeInTheDocument()
    fail = false
    fireEvent.click(retry)
    expect(await screen.findByText('second page')).toBeInTheDocument()
    expect(fetchLogs.mock.calls.at(-1)![0].cursor).toBe('c2')
  })

  it('selects a histogram bucket from the keyboard', async () => {
    const fetchHistogram = vi.fn().mockResolvedValue([
      { count: 3, levels: { ERROR: 3 }, timestamp: '2026-12-02T11:00:00Z' },
      { count: 1, levels: { ERROR: 1 }, timestamp: '2026-12-02T11:30:00Z' },
    ])
    renderExplorer(
      vi.fn().mockResolvedValue(page([entry('boom')])),
      histogramProps(fetchHistogram),
    )
    const bucket = await screen.findByRole('button', {
      name: '02 Dec 2026 11:00 · 3 events',
    })
    expect(bucket).toHaveAttribute('aria-pressed', 'false')
    fireEvent.click(bucket)
    expect(bucket).toHaveAttribute('aria-pressed', 'true')
  })

  it('opens the details of a log row with a button', async () => {
    renderExplorer(
      vi.fn().mockResolvedValue(page([entry('boom', 'ERROR', { a: 1 })])),
    )
    const toggle = await screen.findByRole('button', { name: 'Show details' })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(toggle)
    expect(
      screen.getByRole('button', { name: 'Hide details' }),
    ).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByRole('tab', { name: 'JSON' })).toBeInTheDocument()
  })
})
