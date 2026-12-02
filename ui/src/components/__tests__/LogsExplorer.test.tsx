import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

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

function renderExplorer(fetchLogs: ReturnType<typeof vi.fn>) {
  return render(
    <LogsExplorer
      environments={[]}
      fetchHistogram={vi.fn().mockResolvedValue([])}
      fetchLogs={fetchLogs}
      queryKey={['test-logs']}
      sources={[{ defaultEnvironments: [], id: 'src-1', label: 'Source' }]}
      storageKey="imbi.logs.test"
    />,
  )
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
})
