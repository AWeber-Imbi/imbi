import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { rebase, usePreference } from '../usePreference'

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
    // The save does not finish: a reload now must still show the change.
    let finish = () => undefined as void
    server.put = (value) =>
      new Promise((resolve) => {
        finish = () => resolve({ value, version: 1 })
      })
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
    // Empty the save queue for the next test.
    await act(async () => finish())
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

  it('saves a change made during recovery after the recovery save', async () => {
    const saved: unknown[] = []
    let finishRecovery = () => undefined as void
    server.put = (value) => {
      saved.push(value)
      const body = { value, version: saved.length }
      if (saved.length > 1) return Promise.resolve(body)
      return new Promise((resolve) => {
        finishRecovery = () => resolve(body)
      })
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
    await waitFor(() => expect(saved).toHaveLength(1))
    let update!: Promise<void>
    act(() => {
      update = result.current.update(() => ({ rail: false }))
    })
    // The newer change waits for the recovery save.
    await Promise.resolve()
    expect(saved).toHaveLength(1)
    finishRecovery()
    await act(() => update)
    expect(saved).toEqual([{ rail: true }, { rail: false }])
    vi.mocked(localStorage.getItem).mockImplementation(() => null)
  })
})

describe('rebase', () => {
  it('applies only the change made here to the server value', () => {
    const base = { orgs: { acme: { items: [] } } }
    const local = { orgs: { acme: { items: ['a'] } } }
    const server = { orgs: { acme: { items: [] }, beta: { items: ['b'] } } }
    expect(rebase(base, local, server)).toEqual({
      orgs: { acme: { items: ['a'] }, beta: { items: ['b'] } },
    })
    // A key removed here goes; a key not changed here keeps the server's.
    expect(rebase({ a: 1, b: 1 }, { b: 1 }, { a: 1, b: 2 })).toEqual({ b: 2 })
  })
})
