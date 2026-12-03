import { create } from 'zustand'

interface ApiDown {
  lastOkAt: null | number
  lastResponse: string
}

// Gateway answers a proxy gives when imbi-api is down or restarting.
export const UNAVAILABLE_STATUSES = new Set([502, 503, 504])

let lastOkAt: null | number = null

export const useApiStatusStore = create<{ down: ApiDown | null }>(() => ({
  down: null,
}))

/** Mark the API down; with no response, the request failed on the network. */
export function markApiDown(response?: Response): void {
  const lastResponse = response
    ? `${response.status} ${response.statusText}`.trim()
    : 'Network error'
  if (useApiStatusStore.getState().down?.lastResponse === lastResponse) return
  useApiStatusStore.setState({ down: { lastOkAt, lastResponse } })
}

export function markApiUp(): void {
  lastOkAt = Date.now()
  useApiStatusStore.setState({ down: null })
}

/** Record whether a response means the API is reachable. */
export function trackApiResponse(response: Response): void {
  if (UNAVAILABLE_STATUSES.has(response.status)) {
    markApiDown(response)
  } else {
    lastOkAt = Date.now()
  }
}
