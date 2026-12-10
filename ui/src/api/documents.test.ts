// The document lists load whole so that a deep link and the index can
// find any document: pin that the pager follows every next cursor.
import { afterEach, describe, expect, it, vi } from 'vitest'

import { apiClient } from './client'
import { listAgentDocuments } from './endpoints'

const page = (ids: string[], next?: string) => ({
  data: { data: ids.map((id) => ({ id })) },
  headers: new Headers(
    next ? { link: `</api/x?cursor=${next}&limit=500>; rel="next"` } : {},
  ),
})

describe('listAllDocuments', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('follows the next cursor until the last page', async () => {
    const get = vi
      .spyOn(apiClient, 'getWithHeaders')
      .mockResolvedValueOnce(page(['a', 'b'], 'c2'))
      .mockResolvedValueOnce(page(['c']))
    const documents = await listAgentDocuments('acme', 'triage')
    expect(documents.map((d) => d.id)).toEqual(['a', 'b', 'c'])
    expect(get).toHaveBeenCalledTimes(2)
    expect(get.mock.calls[0][1]).toEqual({ cursor: undefined, limit: 500 })
    expect(get.mock.calls[1][1]).toEqual({ cursor: 'c2', limit: 500 })
  })
})
