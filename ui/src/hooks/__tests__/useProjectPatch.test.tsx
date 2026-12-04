import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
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

  it('rolls back on error and toasts', async () => {
    vi.spyOn(endpoints, 'patchProject').mockRejectedValue(
      new ApiError(400, 'Bad Request', { detail: 'nope' }),
    )

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await expect(
      act(async () => {
        await result.current.patch('/name', 'Beta')
      }),
    ).rejects.toThrow()

    expect(qc.getQueryData(['project', 'o', 'p1'])).toEqual(baseProject)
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

  it('does not roll back to stale snapshot when optimistic apply was skipped', async () => {
    // Force the optimistic update to be skipped (nested path throws) then
    // fail the network PATCH; the cached project should be unchanged (not
    // overwritten with a stale snapshot).
    vi.spyOn(endpoints, 'patchProject').mockRejectedValue(
      new ApiError(500, 'Internal Server Error', { detail: 'boom' }),
    )

    const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
      wrapper: wrapper(qc),
    })

    await expect(
      act(async () => {
        await result.current.patch('/team/slug', 'new-team')
      }),
    ).rejects.toThrow()

    expect(qc.getQueryData(['project', 'o', 'p1'])).toEqual(baseProject)
    expect(toast.error).toHaveBeenCalled()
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
    // One controlled PATCH per path, so the test sets the response order.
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
    const fail = () => new ApiError(409, 'Conflict', { detail: 'no' })
    const cached = () =>
      qc.getQueryData<typeof baseProject>(['project', 'o', 'p1'])

    it('keeps a saved field when an earlier patch fails later', async () => {
      const calls = deferPatches()
      const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
        wrapper: wrapper(qc),
      })
      let first!: Promise<void>
      act(() => {
        first = result.current.patch('/name', 'Beta')
      })
      act(() => {
        void result.current.patch('/description', 'new desc')
      })
      // The server stores the description and rejects the name.
      await act(async () => {
        calls.get('/description')!.resolve(baseProject)
      })
      await act(async () => {
        calls.get('/name')!.reject(fail())
        await first.catch(() => undefined)
      })
      expect(cached()?.description).toBe('new desc')
      expect(cached()?.name).toBe('Alpha')
    })

    it('restores every field when both patches fail, first one first', async () => {
      const calls = deferPatches()
      const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
        wrapper: wrapper(qc),
      })
      let first!: Promise<void>
      let second!: Promise<void>
      act(() => {
        first = result.current.patch('/name', 'Beta')
      })
      act(() => {
        second = result.current.patch('/description', 'new desc')
      })
      await act(async () => {
        calls.get('/name')!.reject(fail())
        await first.catch(() => undefined)
      })
      await act(async () => {
        calls.get('/description')!.reject(fail())
        await second.catch(() => undefined)
      })
      expect(cached()).toEqual(baseProject)
    })

    it('refetches the project after a failed patch', async () => {
      const calls = deferPatches()
      const invalidate = vi.spyOn(qc, 'invalidateQueries')
      const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
        wrapper: wrapper(qc),
      })
      let first!: Promise<void>
      act(() => {
        first = result.current.patch('/name', 'Beta')
      })
      await act(async () => {
        calls.get('/name')!.reject(fail())
        await first.catch(() => undefined)
      })
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ['project', 'o', 'p1'],
      })
    })

    it('keeps each in-flight path pending', async () => {
      const calls = deferPatches()
      const { result } = renderHook(() => useProjectPatch('o', 'p1'), {
        wrapper: wrapper(qc),
      })
      act(() => {
        void result.current.patch('/name', 'Beta')
      })
      act(() => {
        void result.current.patch('/description', 'new desc')
      })
      expect([...result.current.pendingPaths].sort()).toEqual([
        '/description',
        '/name',
      ])
      await act(async () => {
        calls.get('/description')!.resolve(baseProject)
      })
      expect([...result.current.pendingPaths]).toEqual(['/name'])
    })
  })
})
