import { afterEach, describe, expect, it, vi } from 'vitest'

import { ThemeProvider } from '@/contexts/ThemeContext'
import {
  markApiDown,
  markApiUp,
  useApiStatusStore,
} from '@/stores/apiStatusStore'
import { useAuthStore } from '@/stores/authStore'
import { act, fireEvent, render, screen, waitFor } from '@/test/utils'

import { ApiUnavailable } from '../ApiUnavailable'

function renderScreen() {
  return render(
    <ThemeProvider>
      <p>Project page</p>
      <ApiUnavailable />
    </ThemeProvider>,
  )
}

describe('ApiUnavailable', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    act(() => markApiUp())
  })

  it('renders nothing while the API is up', () => {
    renderScreen()
    expect(screen.queryByText(/can't reach its API/)).toBeNull()
  })

  it('makes the app inert while shown and restores focus after', () => {
    const appRoot = document.createElement('div')
    appRoot.id = 'root'
    const field = document.createElement('input')
    appRoot.append(field)
    document.body.append(appRoot)
    field.focus()
    act(() => markApiDown())
    renderScreen()
    expect(appRoot.inert).toBe(true)
    expect(screen.getByRole('alertdialog')).toHaveFocus()
    act(() => markApiUp())
    expect(appRoot.inert).toBe(false)
    expect(field).toHaveFocus()
    appRoot.remove()
  })

  it('cancels an in-flight probe when it closes', async () => {
    const fetchMock = vi.fn(
      (_url: string, init: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener('abort', () =>
            reject(new DOMException('aborted', 'AbortError')),
          )
        }),
    )
    vi.stubGlobal('fetch', fetchMock)
    act(() => markApiDown())
    renderScreen()
    fireEvent.click(screen.getByRole('button', { name: /Retry now/ }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    act(() => markApiUp())
    expect(fetchMock.mock.calls[0][1].signal?.aborted).toBe(true)
    await act(async () => {})
    expect(useApiStatusStore.getState().down).toBeNull()
  })

  it('stays up while the API still fails', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response(null, { status: 503 })),
    )
    act(() => markApiDown())
    renderScreen()
    fireEvent.click(screen.getByRole('button', { name: /Retry now/ }))
    expect(await screen.findByText('attempt 2')).toBeInTheDocument()
    expect(screen.getByText('503')).toBeInTheDocument()
  })

  it('goes away and keeps the page when the API answers', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response('{}', { status: 200 })),
    )
    act(() => markApiDown(new Response(null, { status: 502 })))
    renderScreen()
    expect(screen.getByText("Imbi can't reach its API")).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Retry now/ }))
    await waitFor(() =>
      expect(screen.queryByText(/can't reach its API/)).toBeNull(),
    )
    expect(screen.getByText('Project page')).toBeInTheDocument()
  })

  it('gets an access token on recovery when bootstrap could not', async () => {
    act(() => useAuthStore.getState().clearTokens())
    const exp = Math.floor(Date.now() / 1000) + 3600
    const fresh = `e30.${btoa(JSON.stringify({ exp, iat: 1, sub: 'u' }))}.sig`
    const fetchMock = vi.fn((url: string) =>
      Promise.resolve(
        url.endsWith('/auth/token/refresh')
          ? Response.json({ access_token: fresh })
          : new Response('{}', { status: 200 }),
      ),
    )
    vi.stubGlobal('fetch', fetchMock)
    act(() => markApiDown())
    renderScreen()
    fireEvent.click(screen.getByRole('button', { name: /Retry now/ }))
    await waitFor(() => expect(useAuthStore.getState().accessToken).toBe(fresh))
    act(() => useAuthStore.getState().clearTokens())
  })
})
