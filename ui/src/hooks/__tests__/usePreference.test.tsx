import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { usePreference } from '../usePreference'

const server = vi.hoisted(() => ({
  put: undefined as ((value: unknown) => Promise<unknown>) | undefined,
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/client', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/api/client')>()
  return {
    ...real,
    apiClient: {
      get: vi.fn(async () => {
        throw new real.ApiError(404, 'Not Found')
      }),
      put: vi.fn(async (_path: string, body: { value: unknown }) =>
        server.put!(body.value),
      ),
    },
  }
})

const parse = (raw: unknown) => ({
  rail: (raw as null | { rail?: boolean })?.rail === true,
})

const client = new QueryClient({
  defaultOptions: { queries: { retry: false } },
})

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

describe('usePreference', () => {
  it('keeps a change in this browser before the save finishes', async () => {
    // The save never finishes: a reload now must still show the change.
    server.put = () => new Promise(() => undefined)
    const { result } = renderHook(() => usePreference('ui', parse), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isLoaded).toBe(true))
    act(() => {
      void result.current.update(() => ({ rail: true }))
    })
    await waitFor(() => expect(result.current.value).toEqual({ rail: true }))
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'preferences.ui',
      JSON.stringify({ rail: true }),
    )
  })

  it('saves a change that a reload cut off, instead of reading the server', async () => {
    const saved: unknown[] = []
    server.put = async (value) => {
      saved.push(value)
      return { value, version: 1 }
    }
    vi.mocked(localStorage.getItem).mockImplementation((key) =>
      key === 'preferences.ui'
        ? JSON.stringify({ rail: true })
        : key === 'preferences.ui.pending'
          ? '1'
          : null,
    )
    client.clear()
    const { result } = renderHook(() => usePreference('ui', parse), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isLoaded).toBe(true))
    expect(result.current.value).toEqual({ rail: true })
    expect(saved).toEqual([{ rail: true }])
    expect(localStorage.removeItem).toHaveBeenCalledWith(
      'preferences.ui.pending',
    )
    vi.mocked(localStorage.getItem).mockImplementation(() => null)
  })
})
