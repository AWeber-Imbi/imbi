import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'

import { ReleaseBuildWatcher } from './ReleaseBuildWatcher'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async () => {
  const actual =
    await vi.importActual<typeof import('@/api/endpoints')>('@/api/endpoints')
  return {
    ...actual,
    getPromoteStatus: vi.fn(),
  }
})

vi.mock('sonner', () => ({
  toast: {
    dismiss: vi.fn(),
    error: vi.fn(),
    loading: vi.fn(),
    message: vi.fn(),
    success: vi.fn(),
  },
}))

function renderWatcher(
  props: Partial<{
    envName: null | string
    onTerminal: () => void
    runUrl: null | string
    silent: boolean
    tag: string
    toastId: string
  }> = {},
) {
  const onTerminal = props.onTerminal ?? vi.fn()
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const utils = render(
    <QueryClientProvider client={client}>
      <ReleaseBuildWatcher
        envName={props.envName === undefined ? 'staging' : props.envName}
        onTerminal={onTerminal}
        orgSlug="acme"
        projectId="p1"
        runUrl={props.runUrl ?? null}
        silent={props.silent ?? false}
        tag={props.tag ?? '0.1.5'}
        toastId={props.toastId ?? 'toast-1'}
      />
    </QueryClientProvider>,
  )
  return { ...utils, client, onTerminal }
}

function status(
  overrides: Partial<endpoints.PromoteStatus> = {},
): endpoints.PromoteStatus {
  return {
    artifact_run_id: '4242',
    artifact_run_url: 'https://ghe/run/4242',
    committish: 'e6a13a0',
    environment: 'staging',
    error: null,
    from_environment: 'testing',
    requested_by: 'daves@aweber.com',
    status: 'building',
    tag: '0.1.5',
    updated_at: null,
    ...overrides,
  }
}

describe('ReleaseBuildWatcher', () => {
  let getPromoteStatus: ReturnType<typeof vi.fn>
  let toast: {
    dismiss: ReturnType<typeof vi.fn>
    error: ReturnType<typeof vi.fn>
    loading: ReturnType<typeof vi.fn>
    message: ReturnType<typeof vi.fn>
    success: ReturnType<typeof vi.fn>
  }

  beforeEach(async () => {
    getPromoteStatus = vi.mocked(endpoints.getPromoteStatus)
    const sonner = await import('sonner')
    toast = sonner.toast as unknown as typeof toast
    getPromoteStatus.mockReset()
    toast.dismiss.mockReset()
    toast.error.mockReset()
    toast.loading.mockReset()
    toast.message.mockReset()
    toast.success.mockReset()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders nothing', async () => {
    getPromoteStatus.mockResolvedValue(status())
    const { container } = renderWatcher()
    expect(container.firstChild).toBeNull()
  })

  it('shows a build toast while building', async () => {
    getPromoteStatus.mockResolvedValue(status())
    const { onTerminal } = renderWatcher()
    await waitFor(() => {
      expect(toast.loading).toHaveBeenCalled()
    })
    expect(onTerminal).not.toHaveBeenCalled()
    expect(toast.loading.mock.calls[0][0]).toMatch(/Building release 0\.1\.5/)
  })

  it('says nothing while the page banners the same promote', async () => {
    // The banner is on screen for as long as the promote runs, sits above
    // the affordances it disables, and says all of this already — so the
    // corner toast is a second copy of a fact that is not in doubt.
    getPromoteStatus.mockResolvedValue(status({ status: 'deploy_failed' }))
    const { onTerminal } = renderWatcher({ silent: true })
    await waitFor(() => expect(onTerminal).toHaveBeenCalled())
    expect(toast.error).not.toHaveBeenCalled()
    expect(toast.loading).not.toHaveBeenCalled()
    // The dispatch toast predates both this watcher and the banner.
    expect(toast.dismiss).toHaveBeenCalledWith('toast-1')
  })

  it('keeps watching through the deploy phase', async () => {
    // ``deploying`` is not terminal: the rollout's outcome arrives on
    // this same status, so handing off here would drop it.
    getPromoteStatus.mockResolvedValue(status({ status: 'deploying' }))
    const { onTerminal } = renderWatcher()
    await waitFor(() => {
      expect(toast.loading).toHaveBeenCalled()
    })
    expect(toast.loading.mock.calls[0][0]).toMatch(/Deploying 0\.1\.5 to/)
    expect(onTerminal).not.toHaveBeenCalled()
  })

  it('reads the status of its own tag, not the last promote (UI-6)', async () => {
    // A later promote (0.1.11) wrote over the project status before a
    // poll saw this promote's result. The record of its tag still has it.
    getPromoteStatus.mockImplementation(
      async (_org: string, _project: string, _signal: unknown, tag?: string) =>
        tag === '0.1.10'
          ? status({ status: 'success', tag: '0.1.10' })
          : status({ status: 'building', tag: '0.1.11' }),
    )
    const { onTerminal } = renderWatcher({ tag: '0.1.10' })
    await waitFor(() => expect(onTerminal).toHaveBeenCalledTimes(1))
    expect(toast.success.mock.calls[0][0]).toMatch(/Released 0\.1\.10/)
  })

  it('does not settle on an earlier promote of the same tag', async () => {
    // The 1st promote of 0.1.5 ends; the tag is promoted again.
    getPromoteStatus.mockResolvedValue(status({ status: 'deploy_failed' }))
    const first = renderWatcher()
    await waitFor(() => expect(first.onTerminal).toHaveBeenCalled())
    first.unmount()
    // The promote again comes later than the unmount.
    await new Promise((resolve) => setTimeout(resolve, 10))
    getPromoteStatus.mockResolvedValue(status({ status: 'building' }))
    const onTerminal = vi.fn()
    render(
      <QueryClientProvider client={first.client}>
        <ReleaseBuildWatcher
          envName="staging"
          onTerminal={onTerminal}
          orgSlug="acme"
          projectId="p1"
          tag="0.1.5"
          toastId="toast-2"
        />
      </QueryClientProvider>,
    )
    await waitFor(() => expect(getPromoteStatus).toHaveBeenCalledTimes(2))
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(onTerminal).not.toHaveBeenCalled()
  })

  it('reports success', async () => {
    getPromoteStatus.mockResolvedValue(status({ status: 'success' }))
    const { onTerminal } = renderWatcher()
    await waitFor(() => {
      expect(toast.success).toHaveBeenCalled()
      expect(onTerminal).toHaveBeenCalled()
    })
    expect(toast.success.mock.calls[0][0]).toMatch(/Released 0\.1\.5/)
    expect(toast.success.mock.calls[0][1].id).toBe('toast-1')
  })

  it('reports a failed build and says the release is blocked', async () => {
    getPromoteStatus.mockResolvedValue(
      status({
        error: 'The release build failure. The release is blocked;',
        status: 'build_failed',
      }),
    )
    const { onTerminal } = renderWatcher()
    await waitFor(() => {
      expect(toast.error).toHaveBeenCalled()
      expect(onTerminal).toHaveBeenCalled()
    })
    expect(toast.error.mock.calls[0][0]).toMatch(/Release build for 0\.1\.5/)
    expect(toast.error.mock.calls[0][1].description).toMatch(/blocked/)
  })

  it('reports a failed rollout and says the release is not blocked', async () => {
    // The mirror of ``build_failed``: the build was green, so the tag is
    // real and redeployable — telling the user it is blocked would send
    // them to unblock something that was never blocked.
    getPromoteStatus.mockResolvedValue(
      status({
        error: 'The deployment of 0.1.5 to staging failure.',
        status: 'deploy_failed',
      }),
    )
    const { onTerminal } = renderWatcher()
    await waitFor(() => {
      expect(toast.error).toHaveBeenCalled()
      expect(onTerminal).toHaveBeenCalled()
    })
    expect(toast.error.mock.calls[0][0]).toMatch(/Deploying 0\.1\.5 to staging/)
    expect(toast.error.mock.calls[0][1].description).not.toMatch(/blocked;/)
  })

  it('distinguishes a lost build from a failed one', async () => {
    // ``failed`` means Imbi could not confirm or finish, and the tag is
    // deliberately still shippable — so this must not read as an error.
    getPromoteStatus.mockResolvedValue(
      status({ error: 'no run id', status: 'failed' }),
    )
    const { onTerminal } = renderWatcher()
    await waitFor(() => {
      expect(toast.message).toHaveBeenCalled()
      expect(onTerminal).toHaveBeenCalled()
    })
    expect(toast.error).not.toHaveBeenCalled()
    expect(toast.message.mock.calls[0][0]).toMatch(/Lost track/)
  })

  it('omits the environment for a release-only cut', async () => {
    getPromoteStatus.mockResolvedValue(
      status({ environment: null, status: 'success' }),
    )
    renderWatcher({ envName: null })
    await waitFor(() => {
      expect(toast.success).toHaveBeenCalled()
    })
    expect(toast.success.mock.calls[0][0]).toBe('Released 0.1.5')
  })

  it('links the toast action at the build run', async () => {
    getPromoteStatus.mockResolvedValue(status({ status: 'success' }))
    renderWatcher()
    await waitFor(() => {
      expect(toast.success).toHaveBeenCalled()
    })
    const opts = toast.success.mock.calls[0][1]
    expect(opts.action.label).toBe('View build')
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
    opts.action.onClick()
    expect(openSpy).toHaveBeenCalledWith(
      'https://ghe/run/4242',
      '_blank',
      'noopener',
    )
  })

  // Slow by design: the watcher sets ``retry: 3``, so a persistent
  // error only surfaces after TanStack's backoff (1s + 2s + 4s) is
  // exhausted. Waiting it out tests the real give-up path rather than
  // weakening the component's retry policy for the test's convenience.
  it('gives up when status polling errors out', async () => {
    getPromoteStatus.mockRejectedValue(new Error('boom'))
    const { onTerminal } = renderWatcher()
    await waitFor(
      () => {
        expect(toast.message).toHaveBeenCalled()
        expect(onTerminal).toHaveBeenCalled()
      },
      { timeout: 15_000 },
    )
    expect(toast.message.mock.calls[0][1].description).toMatch(/polling failed/)
  }, 20_000)
})
