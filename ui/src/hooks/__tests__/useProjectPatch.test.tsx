import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { toast } from 'sonner'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'

import { useProjectPatch } from '../useProjectPatch'

vi.mock('sonner', () => ({ toast: { error: vi.fn() } }))

function wrapper(qc: QueryClient) {
  return ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  )
}

const baseProject = {
  description: 'desc',
  id: 'p1',
  name: 'Alpha',
  slug: 'alpha',
  team: { name: 'T', organization: { slug: 'o' }, slug: 't' },
} as unknown as import('@/types').Project

describe('useProjectPatch', () => {
  let qc: QueryClient

  beforeEach(() => {
    qc = new QueryClient({
      defaultOptions: {
        mutations: { retry: false },
        queries: { retry: false },
      },
    })
    qc.setQueryData(['project', 'o', 'p1'], baseProject)
    vi.restoreAllMocks()
    vi.clearAllMocks()
  })

  it('applies optimistic update and leaves it in cache on success', async () => {
    // The hook invalidates the project query after a successful PATCH rather
    // than writing the server response into the cache (the PATCH and GET
    // bodies can differ in shape). Until the next GET completes, the cache
    // holds the locally-applied optimistic value. Use a server payload that
    // intentionally differs from the optimistic value so this test would fail
    // if the hook ever started writing the PATCH response back into cache.
    const optimistic = { ...baseProject, name: 'Beta' }
    const serverPayload = { ...baseProject, name: 'Server Beta' }
    vi.spyOn(endpoints, 'patchProject').mockResolvedValue(
      serverPayload as never,
    )

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await act(async () => {
      await result.current.patch('/name', 'Beta')
    })

    expect(endpoints.patchProject).toHaveBeenCalledWith('o', 'p1', [
      { op: 'add', path: '/name', value: 'Beta' },
    ])
    expect(qc.getQueryData(['project', 'o', 'p1'])).toEqual(optimistic)
  })

  it('refreshes the drift verdict and the list after a patch', async () => {
    vi.spyOn(endpoints, 'patchProject').mockResolvedValue(baseProject as never)
    const invalidate = vi.spyOn(qc, 'invalidateQueries')
    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await act(async () => {
      await result.current.patch('/project_type_slugs', ['library'])
    })

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ['releaseDrift', 'o', 'p1', 'verdicts'],
    })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['projects', 'o'] })
  })

  it('reads the project again on error and toasts', async () => {
    vi.spyOn(endpoints, 'patchProject').mockRejectedValue(
      new ApiError(400, 'Bad Request', { detail: 'nope' }),
    )
    const { patch } = setup()

    await act(() => patch('/name', 'Beta'))

    await waitFor(() => expect(cached()).toEqual(baseProject))
    // Verify the ApiError.response.data.detail branch is used for the toast.
    expect(toast.error).toHaveBeenCalledWith('Save failed: nope')
  })

  it('emits remove op when value is null', async () => {
    const updated = { ...baseProject }
    vi.spyOn(endpoints, 'patchProject').mockResolvedValue(updated as never)

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await act(async () => {
      await result.current.patch('/description', null)
    })

    expect(endpoints.patchProject).toHaveBeenCalledWith('o', 'p1', [
      { op: 'remove', path: '/description' },
    ])
  })

  it('still sends the network PATCH when the optimistic apply fails', async () => {
    // Nested paths are not supported by applyJsonPatch and will throw, so the
    // optimistic update is skipped. After the PATCH succeeds the hook
    // invalidates the query; the cache retains its prior value until the next
    // GET refetches, so it must NOT have been clobbered with a stale snapshot.
    const updated = { ...baseProject, name: 'Beta' }
    const spy = vi
      .spyOn(endpoints, 'patchProject')
      .mockResolvedValue(updated as never)

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await act(async () => {
      await result.current.patch('/team/slug', 'new-team')
    })

    expect(spy).toHaveBeenCalledWith('o', 'p1', [
      { op: 'add', path: '/team/slug', value: 'new-team' },
    ])
    expect(qc.getQueryData(['project', 'o', 'p1'])).toEqual(baseProject)
  })

  it('toasts a failure when the PATCH response carries a failed lifecycle result', async () => {
    // The Imbi state change succeeded but the GitHub plugin's
    // ``on_project_updated`` (e.g. repo rename) failed -- surface it so
    // the operator can fix the sync rather than discover the drift
    // hours later.  ``ok``/``skipped`` results are deliberately silent.
    vi.spyOn(endpoints, 'patchProject').mockResolvedValue({
      ...baseProject,
      lifecycle_results: [
        {
          artifacts: {},
          message: '404 Not Found',
          plugin_id: 'lc-1',
          plugin_slug: 'github-lifecycle',
          status: 'failed',
        },
        {
          artifacts: {},
          message: 'ok',
          plugin_id: 'lc-2',
          plugin_slug: 'other',
          status: 'ok',
        },
      ],
    } as never)

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await act(async () => {
      await result.current.patch('/slug', 'beta')
    })

    expect(toast.error).toHaveBeenCalledTimes(1)
    expect(vi.mocked(toast.error).mock.calls[0][0]).toContain(
      '1 integration failed',
    )
  })

  it('stays silent when every lifecycle result is ok or skipped', async () => {
    vi.spyOn(endpoints, 'patchProject').mockResolvedValue({
      ...baseProject,
      lifecycle_results: [
        {
          artifacts: {},
          message: 'Updated o/r',
          plugin_id: 'lc-1',
          plugin_slug: 'github-lifecycle',
          status: 'ok',
        },
      ],
    } as never)

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await act(async () => {
      await result.current.patch('/slug', 'beta')
    })

    expect(toast.error).not.toHaveBeenCalled()
  })

  it('forwards transferRepository to patchProject when opted in', async () => {
    const spy = vi
      .spyOn(endpoints, 'patchProject')
      .mockResolvedValue(baseProject as never)

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await act(async () => {
      await result.current.patch('/project_type_slugs', ['api'], {
        transferRepository: true,
      })
    })

    expect(spy).toHaveBeenCalledWith(
      'o',
      'p1',
      [{ op: 'add', path: '/project_type_slugs', value: ['api'] }],
      { transferRepository: true },
    )
  })

  it('tracks pendingPaths during the mutation', async () => {
    let resolveIt!: (v: unknown) => void
    vi.spyOn(endpoints, 'patchProject').mockImplementation(
      () =>
        new Promise((r) => {
          resolveIt = r
        }),
    )

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    act(() => {
      result.current.patch('/name', 'Beta')
    })
    await waitFor(() =>
      expect(result.current.pendingPaths.has('/name')).toBe(true),
    )

    act(() => resolveIt({ ...baseProject, name: 'Beta' }))
    await waitFor(() => expect(result.current.pendingPaths.size).toBe(0))
  })

  describe('overlapping patches (UI-1)', () => {
    it('keeps a saved field when an earlier patch fails later', async () => {
      const calls = deferPatches()
      const { patch } = setup()
      act(() => {
        patch('/name', 'Beta')
        patch('/description', 'new desc')
      })
      // The server stores the description and rejects the name.
      server = { ...baseProject, description: 'new desc' }
      await act(() => calls.get('/description')!.resolve(server))
      await act(() => calls.get('/name')!.reject(conflict()))
      await waitFor(() => expect(cached()).toEqual(server), FAST)
    })

    it('keeps the saved value when an earlier patch of the same path fails', async () => {
      const calls = deferPatches()
      const { patch } = setup()
      act(() => {
        patch('/name', 'Beta')
      })
      const first = calls.get('/name')!
      act(() => {
        patch('/name', 'Gamma')
      })
      server = { ...baseProject, name: 'Gamma' }
      await act(() => calls.get('/name')!.resolve(server))
      await act(() => first.reject(conflict()))
      await waitFor(() => expect(cached()).toEqual(server), FAST)
    })

    it('shows the server values when both patches fail', async () => {
      const calls = deferPatches()
      const { patch } = setup()
      act(() => {
        patch('/name', 'Beta')
        patch('/description', 'new desc')
      })
      await act(() => calls.get('/name')!.reject(conflict()))
      await act(() => calls.get('/description')!.reject(conflict()))
      await waitFor(() => expect(cached()).toEqual(baseProject))
    })

    it('keeps each in-flight path pending', async () => {
      const calls = deferPatches()
      const { patch, result } = setup()
      act(() => {
        patch('/name', 'Beta')
        patch('/description', 'new desc')
      })
      expect([...result.current.pendingPaths].sort()).toEqual([
        '/description',
        '/name',
      ])
      await act(() => calls.get('/description')!.resolve(baseProject))
      expect([...result.current.pendingPaths]).toEqual(['/name'])
    })

    it('keeps a path pending until its last PATCH settles', async () => {
      const calls = deferPatches()
      const { patch, result } = setup()
      act(() => {
        patch('/name', 'Beta')
      })
      const first = calls.get('/name')!
      act(() => {
        patch('/name', 'Gamma')
      })
      await act(() => first.resolve(baseProject))
      expect([...result.current.pendingPaths]).toEqual(['/name'])
      await act(() => calls.get('/name')!.resolve(baseProject))
      expect(result.current.pendingPaths.size).toBe(0)
    })
  })

  it('undoes the failed field when the read also fails', async () => {
    const calls = deferPatches()
    const { patch } = setup()
    // A cancel of the first read would restore the data it started from.
    await waitFor(() => expect(qc.isFetching()).toBe(0))
    act(() => {
      patch('/name', 'Beta')
      patch('/description', 'new desc')
    })
    readFails = true
    await act(() => calls.get('/name')!.reject(conflict()))
    expect(cached()).toEqual({ ...baseProject, description: 'new desc' })
  })

  it('does not restore a rejected value when two PATCHes of a path fail and the read fails', async () => {
    const calls = deferPatches()
    const { patch } = setup()
    await waitFor(() => expect(qc.isFetching()).toBe(0))
    act(() => {
      patch('/name', 'Beta')
    })
    const first = calls.get('/name')!
    act(() => {
      patch('/name', 'Gamma')
    })
    readFails = true
    await act(() => first.reject(conflict()))
    await act(() => calls.get('/name')!.reject(conflict()))
    expect(cached()).toEqual(baseProject)
  })

  it('writes a late accepted value after a later PATCH of the path failed', async () => {
    const calls = deferPatches()
    const { patch } = setup()
    await waitFor(() => expect(qc.isFetching()).toBe(0))
    act(() => {
      patch('/name', 'Beta')
    })
    const first = calls.get('/name')!
    act(() => {
      patch('/name', 'Gamma')
    })
    readFails = true
    await act(() => calls.get('/name')!.reject(conflict()))
    expect(cached()).toEqual(baseProject)
    await act(() => first.resolve(baseProject))
    expect(cached()).toEqual({ ...baseProject, name: 'Beta' })
  })

  it('does not write an earlier accepted value over a later accepted one', async () => {
    const calls = deferPatches()
    const { patch } = setup()
    await waitFor(() => expect(qc.isFetching()).toBe(0))
    act(() => {
      patch('/name', 'Beta')
    })
    const first = calls.get('/name')!
    act(() => {
      patch('/name', 'Gamma')
    })
    readFails = true
    await act(() => calls.get('/name')!.resolve(baseProject))
    await act(() => first.resolve(baseProject))
    expect(cached()).toEqual({ ...baseProject, name: 'Gamma' })
  })

  it('undoes a failed PATCH to the latest accepted value, not a late earlier one', async () => {
    const calls = deferPatches()
    const { patch } = setup()
    await waitFor(() => expect(qc.isFetching()).toBe(0))
    act(() => {
      patch('/name', 'Beta')
    })
    const first = calls.get('/name')!
    act(() => {
      patch('/name', 'Gamma')
    })
    const second = calls.get('/name')!
    act(() => {
      patch('/name', 'Delta')
    })
    readFails = true
    await act(() => second.resolve(baseProject))
    await act(() => first.resolve(baseProject))
    await act(() => calls.get('/name')!.reject(conflict()))
    expect(cached()).toEqual({ ...baseProject, name: 'Gamma' })
  })

  it('writes the accepted value when the last PATCH of the path settles', async () => {
    const calls = deferPatches()
    const { patch } = setup()
    await waitFor(() => expect(qc.isFetching()).toBe(0))
    act(() => {
      patch('/name', 'Beta')
    })
    const a = calls.get('/name')!
    act(() => {
      patch('/name', 'Gamma')
    })
    const b = calls.get('/name')!
    act(() => {
      patch('/name', 'Delta')
    })
    readFails = true
    await act(() => calls.get('/name')!.reject(conflict()))
    expect(cached()).toEqual(baseProject)
    await act(() => a.resolve(baseProject))
    await act(() => b.reject(conflict()))
    expect(cached()).toEqual({ ...baseProject, name: 'Beta' })
  })

  it('keeps the server value when the read after a failed PATCH succeeds', async () => {
    const calls = deferPatches()
    const { patch } = setup()
    await waitFor(() => expect(qc.isFetching()).toBe(0))
    act(() => {
      patch('/name', 'Beta')
    })
    const a = calls.get('/name')!
    act(() => {
      patch('/name', 'Gamma')
    })
    await act(() => a.resolve(baseProject))
    // Another client saves the name, then the second PATCH fails.
    server = { ...baseProject, name: 'Delta' }
    await act(() => calls.get('/name')!.reject(conflict()))
    expect(cached()).toEqual(server)
  })

  it('keeps the cache and toasts when a PATCH fails after a skipped optimistic update', async () => {
    vi.spyOn(endpoints, 'patchProject').mockRejectedValue(conflict())
    const { patch } = setup()
    await waitFor(() => expect(qc.isFetching()).toBe(0))
    readFails = true
    await act(() => patch('/team/slug', 'new-team'))
    expect(cached()).toEqual(baseProject)
    expect(toast.error).toHaveBeenCalledWith('Save failed: no')
  })

  it('reads the project again before the failure reaches the caller', async () => {
    vi.spyOn(endpoints, 'patchProject').mockRejectedValue(conflict())
    const { result } = setup()
    server = { ...baseProject, description: 'server desc' }
    await act(() =>
      result.current.patch('/name', 'Beta').catch(() => {
        // The caller resets its editors from the cache here.
        expect(cached()).toEqual(server)
      }),
    )
    expect.assertions(1)
  })

  // The server project, as the project query reads it.
  let server: typeof baseProject
  // Set to make that read fail.
  let readFails = false

  // Shorter than the 3 s score refresh, which also reads the project.
  const FAST = { timeout: 1000 }
  const cached = () => qc.getQueryData(['project', 'o', 'p1'])
  const conflict = () => new ApiError(409, 'Conflict', { detail: 'no' })

  /** Each PATCH waits until the test settles it by path (the last call
   * of a path wins). */
  function deferPatches() {
    const calls = new Map<
      string,
      { reject: (e: unknown) => void; resolve: (v: unknown) => void }
    >()
    vi.spyOn(endpoints, 'patchProject').mockImplementation(
      (_org, _id, ops) =>
        new Promise((resolve, reject) => {
          calls.set(ops[0].path, { reject, resolve })
        }),
    )
    return calls
  }

  /**
   * The hook beside an observer of the project query, so an
   * invalidation reads `server` again. `patch` ignores the rejection
   * that a failed PATCH returns.
   */
  function setup() {
    server = baseProject
    readFails = false
    const { result } = renderHook(
      () => {
        useQuery({
          queryFn: () =>
            readFails ? Promise.reject(new Error('down')) : server,
          queryKey: ['project', 'o', 'p1'],
        })
        return useProjectPatch('o', 'p1')
      },
      { wrapper: wrapper(qc) },
    )
    const patch = (path: string, value: unknown) =>
      result.current.patch(path, value).catch(() => undefined)
    return { patch, result }
  }
})
