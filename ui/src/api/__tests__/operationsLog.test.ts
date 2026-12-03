import { afterEach, describe, expect, it, vi } from 'vitest'

import { apiClient } from '../client'
import { listOperationsLog } from '../endpoints'

describe('listOperationsLog', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('asks for the metrics aggregates only when the caller wants them', async () => {
    const get = vi
      .spyOn(apiClient, 'getWithHeaders')
      .mockResolvedValue({ data: { data: [] }, headers: new Headers() })
    await listOperationsLog('acme', { limit: 5 })
    await listOperationsLog('acme', { limit: 5, metrics: true })
    expect(get.mock.calls.map(([, query]) => query)).toEqual([
      { include_metrics: false, limit: 5 },
      { limit: 5 },
    ])
  })
})
