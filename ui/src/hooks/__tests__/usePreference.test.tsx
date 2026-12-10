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

// Storage that keeps values, so the pending marker flow runs for real.
// Returns a function that puts back the no-op mock.
function memoryStorage() {
  const items = new Map<string, string>()
  vi.mocked(localStorage.getItem).mockImplementation(
    (key) => items.get(key) ?? null,
  )
  vi.mocked(localStorage.setItem).mockImplementation((key, value) => {
    items.set(key, value)
  })
  vi.mocked(localStorage.removeItem).mockImplementation((key) => {
    items.delete(key)
  })
  return () => {
    vi.mocked(localStorage.getItem).mockImplementation(() => null)
    vi.mocked(localStorage.setItem).mockImplementation(() => undefined)
    vi.mocked(localStorage.removeItem).mockImplementation(() => undefined)
  }
}

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

describe('usePreference', () => {
  it('is not loaded after a failed read', async () => {
    // Only the defaults are left: a caller must not save them.
    client.clear()
    const { apiClient, ApiError } = await import('@/api/client')
    vi.mocked(apiClient.get).mockRejectedValueOnce(
      new ApiError(500, 'Server Error'),
    )
    const { result } = renderHook(() => usePreference('ui', parse), {
      wrapper,
    })
    await waitFor(() =>
      expect(client.getQueryState(['preferences', 'ui'])?.status).toBe('error'),
    )
    expect(result.current.isLoaded).toBe(false)
    client.clear()
  })

  it('stays loaded after a failed refetch', async () => {
    // The value read before stays, so callers keep using it.
    client.clear()
    const { apiClient, ApiError } = await import('@/api/client')
    vi.mocked(apiClient.get).mockResolvedValueOnce({
      value: { rail: true },
      version: 1,
    })
    const { rerender, result } = renderHook(() => usePreference('ui', parse), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isLoaded).toBe(true))
    vi.mocked(apiClient.get).mockRejectedValueOnce(
      new ApiError(500, 'Server Error'),
    )
    await act(() => client.refetchQueries({ queryKey: ['preferences', 'ui'] }))
    expect(client.getQueryState(['preferences', 'ui'])?.status).toBe('error')
    rerender()
    expect(result.current.isLoaded).toBe(true)
    expect(result.current.value).toEqual({ rail: true })
    client.clear()
  })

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

  it('reads the server when a pending change has no base', async () => {
    const saved: unknown[] = []
    server.put = async (value) => {
      saved.push(value)
      return { value, version: 1 }
    }
    vi.mocked(localStorage.getItem).mockImplementation((key) =>
      key === 'preferences.ui'
        ? JSON.stringify({ rail: true })
        : key === 'preferences.ui.pending'
          ? 'null'
          : null,
    )
    client.clear()
    const { result } = renderHook(() => usePreference('ui', parse), {
      wrapper,
    })
    await waitFor(() => expect(result.current.value).toEqual({ rail: false }))
    expect(saved).toEqual([])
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

  it('does not save a recovery that a save before it made needless', async () => {
    const restore = memoryStorage()
    const calls: unknown[] = []
    let finish = () => undefined as void
    server.put = (value) => {
      calls.push(value)
      const body = { value, version: calls.length }
      if (calls.length > 1) return Promise.resolve(body)
      return new Promise((resolve) => {
        finish = () => resolve(body)
      })
    }
    client.clear()
    const { result } = renderHook(() => usePreference('ui', parse), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isLoaded).toBe(true))
    let first!: Promise<void>
    act(() => {
      first = result.current.update(() => ({ rail: true }))
    })
    await waitFor(() => expect(calls).toHaveLength(1))
    // A read starts while the save is pending: it queues a recovery.
    const read = client.refetchQueries({ queryKey: ['preferences', 'ui'] })
    finish()
    await act(() => first)
    await act(() => read)
    expect(calls).toHaveLength(1)
    restore()
    server.put = async (value) => ({ value, version: 1 })
  })

  it('does not save a change queued behind a recovery twice', async () => {
    const { apiClient, ApiError } = await import('@/api/client')
    const restore = memoryStorage()
    const count = (raw: unknown) => ({
      n: (raw as null | { n?: number })?.n ?? 0,
    })
    let stored = { value: {} as unknown, version: 0 }
    vi.mocked(apiClient.get).mockImplementation(async () => stored as never)
    const calls: unknown[] = []
    let finish = () => undefined as void
    server.put = (value) => {
      calls.push(value)
      const body = { value, version: calls.length }
      const done = () => {
        stored = body
        return body
      }
      if (calls.length > 1) return Promise.resolve(done())
      return new Promise((resolve) => {
        finish = () => resolve(done())
      })
    }
    client.clear()
    const { result } = renderHook(() => usePreference('ui', count), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isLoaded).toBe(true))
    const add = (v: { n: number }) => ({ n: v.n + 1 })
    let first!: Promise<void>
    act(() => {
      first = result.current.update(add)
    })
    await waitFor(() => expect(calls).toHaveLength(1))
    // A read queues a recovery behind the save; a change queues after it.
    const read = client.refetchQueries({ queryKey: ['preferences', 'ui'] })
    let second!: Promise<void>
    act(() => {
      second = result.current.update(add)
    })
    finish()
    await act(() => first)
    await act(() => second)
    await act(() => read)
    expect(calls).toEqual([{ n: 1 }, { n: 2 }])
    restore()
    vi.mocked(apiClient.get).mockImplementation(async () => {
      throw new ApiError(404, 'Not Found')
    })
    server.put = async (value) => ({ value, version: 1 })
  })

  it('keeps a queued change pending when the save before it is refused', async () => {
    const { ApiError } = await import('@/api/client')
    const calls: {
      reject: (error: unknown) => void
      resolve: (body: unknown) => void
      value: unknown
    }[] = []
    server.put = (value) =>
      new Promise((resolve, reject) => calls.push({ reject, resolve, value }))
    client.clear()
    const { result } = renderHook(() => usePreference('ui', parse), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isLoaded).toBe(true))
    let first!: Promise<void>
    let second!: Promise<void>
    act(() => {
      first = result.current.update(() => ({ rail: true }))
      second = result.current.update(() => ({ rail: false }))
    })
    await waitFor(() => expect(calls).toHaveLength(1))
    vi.mocked(localStorage.removeItem).mockClear()
    calls[0].reject(new ApiError(500, 'Server Error'))
    await act(() => first.catch(() => undefined))
    // The second change is still queued: its pending marker stays.
    expect(localStorage.removeItem).not.toHaveBeenCalledWith(
      'preferences.ui.pending',
    )
    expect(result.current.value).toEqual({ rail: false })
    // Empty the save queue for the next test.
    await waitFor(() => expect(calls).toHaveLength(2))
    calls[1].resolve({ value: calls[1].value, version: 1 })
    await act(() => second)
    server.put = async (value) => ({ value, version: 1 })
  })

  it('keeps a queued change pending on the value saved before it', async () => {
    const calls: {
      resolve: (body: unknown) => void
      value: unknown
    }[] = []
    server.put = (value) =>
      new Promise((resolve) => calls.push({ resolve, value }))
    client.clear()
    const { result } = renderHook(() => usePreference('ui', parse), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isLoaded).toBe(true))
    vi.mocked(localStorage.setItem).mockClear()
    let first!: Promise<void>
    let second!: Promise<void>
    act(() => {
      first = result.current.update(() => ({ rail: true }))
      second = result.current.update(() => ({ rail: false }))
    })
    // The base has the shape of the change (parsed), not the raw {}.
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'preferences.ui.pending',
      JSON.stringify({ rail: false }),
    )
    await waitFor(() => expect(calls).toHaveLength(1))
    calls[0].resolve({ value: calls[0].value, version: 1 })
    await act(() => first)
    // The second change is pending on the value the first one saved.
    expect(localStorage.setItem).toHaveBeenLastCalledWith(
      'preferences.ui.pending',
      JSON.stringify({ rail: true }),
    )
    await waitFor(() => expect(calls).toHaveLength(2))
    calls[1].resolve({ value: calls[1].value, version: 2 })
    await act(() => second)
    server.put = async (value) => ({ value, version: 1 })
  })

  it('keeps changes from elsewhere in the value shown while a change is queued', async () => {
    const orgs = (raw: unknown) =>
      raw !== null && typeof raw === 'object'
        ? (raw as Record<string, unknown>)
        : {}
    const calls: {
      resolve: (body: unknown) => void
      value: unknown
    }[] = []
    server.put = (value) =>
      new Promise((resolve) => calls.push({ resolve, value }))
    client.clear()
    const { result } = renderHook(() => usePreference('shortcuts', orgs), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isLoaded).toBe(true))
    let first!: Promise<void>
    let second!: Promise<void>
    act(() => {
      first = result.current.update((v) => ({ ...v, acme: ['a'] }))
      second = result.current.update((v) => ({ ...v, acme: [] }))
    })
    await waitFor(() => expect(calls).toHaveLength(1))
    vi.mocked(localStorage.setItem).mockClear()
    // Another browser added beta; the first save keeps it.
    const saved = { acme: ['a'], beta: ['b'] }
    calls[0].resolve({ value: saved, version: 1 })
    await act(() => first)
    const shown = { acme: [], beta: ['b'] }
    await waitFor(() => expect(result.current.value).toEqual(shown))
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'preferences.shortcuts',
      JSON.stringify(shown),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'preferences.shortcuts.pending',
      JSON.stringify(saved),
    )
    // A reload now saves the queued undo and keeps beta.
    expect(rebase(saved, shown, saved)).toEqual(shown)
    await waitFor(() => expect(calls).toHaveLength(2))
    calls[1].resolve({ value: calls[1].value, version: 2 })
    await act(() => second)
    server.put = async (value) => ({ value, version: 1 })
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
