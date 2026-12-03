import { beforeEach, describe, expect, it } from 'vitest'

import {
  markApiUp,
  trackApiResponse,
  useApiStatusStore,
} from './apiStatusStore'

describe('apiStatusStore', () => {
  beforeEach(() => markApiUp())

  it('marks the API down on a gateway status', () => {
    trackApiResponse(new Response(null, { status: 503 }))
    expect(useApiStatusStore.getState().down?.lastResponse).toBe('503')
  })

  it('ignores ordinary errors', () => {
    trackApiResponse(new Response(null, { status: 500 }))
    trackApiResponse(new Response(null, { status: 404 }))
    expect(useApiStatusStore.getState().down).toBeNull()
  })

  it('records the last successful contact and clears on recovery', () => {
    trackApiResponse(new Response(null, { status: 200 }))
    trackApiResponse(new Response(null, { status: 502 }))
    expect(useApiStatusStore.getState().down?.lastOkAt).toBeTypeOf('number')
    markApiUp()
    expect(useApiStatusStore.getState().down).toBeNull()
  })
})
