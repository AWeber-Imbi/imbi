import { useCallback, useEffect, useId, useRef, useState } from 'react'

import { useQueryClient } from '@tanstack/react-query'
import { Check, CloudOff, Copy, RefreshCw } from 'lucide-react'
import { createPortal } from 'react-dom'

import { apiUrl, refreshAccessToken } from '@/api/client'
import logoDark from '@/assets/logo-dark.svg'
import logoLight from '@/assets/logo-light.svg'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Progress } from '@/components/ui/progress'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { StatusBadge } from '@/components/ui/status-badge'
import { useTheme } from '@/contexts/ThemeContext'
import { useClipboard } from '@/hooks/useClipboard'
import {
  markApiDown,
  markApiUp,
  useApiStatusStore,
} from '@/stores/apiStatusStore'
import { useAuthStore } from '@/stores/authStore'

// Seconds to wait before each automatic attempt; the last value repeats.
const RETRY_SCHEDULE = [5, 10, 20, 30]
const STATUS_PATH = '/status'
// A probe that hangs must not stop the retry loop.
const PROBE_TIMEOUT_MS = 10_000

/**
 * Full-screen overlay shown while imbi-api is unreachable. The app stays
 * mounted underneath, so when the API answers again the overlay goes away
 * and the user is back on the same screen with its state intact.
 */
export function ApiUnavailable() {
  const down = useApiStatusStore((s) => s.down)
  if (!down) return null
  return (
    <ApiUnavailableScreen
      lastOkAt={down.lastOkAt}
      lastResponse={down.lastResponse}
    />
  )
}

function ApiUnavailableScreen({
  lastOkAt,
  lastResponse,
}: {
  lastOkAt: null | number
  lastResponse: string
}) {
  const queryClient = useQueryClient()
  const { isDarkMode } = useTheme()
  const { copied, copy } = useClipboard()
  const [attempt, setAttempt] = useState(1)
  const [remaining, setRemaining] = useState(delayFor(1))
  const [checking, setChecking] = useState(false)
  const dialogRef = useRef<HTMLDivElement>(null)
  // Cancels the in-flight probe when the screen unmounts.
  const unmountRef = useRef(new AbortController())
  const titleId = useId()
  const total = delayFor(attempt)

  const check = useCallback(async () => {
    const unmounted = unmountRef.current.signal
    setChecking(true)
    try {
      const response = await fetch(apiUrl(STATUS_PATH), {
        credentials: 'include',
        signal: AbortSignal.any([
          unmounted,
          AbortSignal.timeout(PROBE_TIMEOUT_MS),
        ]),
      })
      if (response.ok) {
        markApiUp()
        // A bootstrap during the outage stored no access token, and the
        // auth-gated queries stay disabled until one exists.
        const { accessToken, isTokenExpired } = useAuthStore.getState()
        if (!accessToken || isTokenExpired()) {
          await refreshAccessToken().catch(() => undefined)
        }
        void queryClient.invalidateQueries()
        return
      }
      markApiDown(response)
    } catch {
      if (unmounted.aborted) return
      markApiDown()
    }
    setChecking(false)
    setAttempt(attempt + 1)
    setRemaining(delayFor(attempt + 1))
  }, [attempt, queryClient])

  // Modal: keep keyboard and pointer input out of the page underneath.
  useEffect(() => {
    const appRoot = document.getElementById('root')
    const previousFocus = document.activeElement
    if (appRoot) appRoot.inert = true
    dialogRef.current?.focus()
    // Fresh per mount: StrictMode runs this effect twice in development.
    const unmount = new AbortController()
    unmountRef.current = unmount
    return () => {
      unmount.abort()
      if (appRoot) appRoot.inert = false
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) {
        previousFocus.focus()
      }
    }
  }, [])

  useEffect(() => {
    if (checking) return
    if (remaining <= 0) {
      void check()
      return
    }
    const timer = setTimeout(() => setRemaining((r) => r - 1), 1000)
    return () => clearTimeout(timer)
  }, [check, checking, remaining])

  const pct = checking ? 100 : Math.round(((total - remaining) / total) * 100)
  const endpoint = `GET ${apiUrl(STATUS_PATH)}`
  const details = [
    `Endpoint: ${endpoint}`,
    `Last response: ${lastResponse}`,
    `Last successful contact: ${
      lastOkAt ? new Date(lastOkAt).toISOString() : 'none this session'
    }`,
    `Page: ${window.location.href}`,
  ].join('\n')

  return createPortal(
    <div
      aria-labelledby={titleId}
      aria-modal="true"
      className="bg-tertiary text-primary fixed inset-0 z-100 flex flex-col overflow-auto outline-none"
      ref={dialogRef}
      role="alertdialog"
      tabIndex={-1}
    >
      <header className="border-tertiary bg-primary flex min-h-14 items-center gap-6 border-b px-6">
        <div className="flex items-center gap-2">
          <img
            alt=""
            className="size-6"
            src={isDarkMode ? logoDark : logoLight}
          />
          <span className="font-semibold">Imbi</span>
        </div>
        <StatusBadge className="ml-auto" status="danger">
          API offline
        </StatusBadge>
      </header>

      <main className="flex grow justify-center px-6 py-16">
        <div className="flex w-full max-w-150 flex-col gap-4">
          <Card className="flex flex-col gap-5 p-6">
            <div className="flex items-start gap-4">
              <div className="bg-danger text-danger flex size-12 shrink-0 items-center justify-center rounded-full">
                <CloudOff aria-hidden="true" className="size-6" />
              </div>
              <div className="flex flex-col gap-1">
                <h1 className="text-2xl font-medium" id={titleId}>
                  Imbi can&apos;t reach its API
                </h1>
                <p className="text-secondary text-sm leading-relaxed">
                  Nothing you saved is lost. Imbi keeps trying to reconnect and
                  picks up where you left off as soon as the API responds.
                </p>
              </div>
            </div>

            <div
              aria-live="polite"
              className="border-tertiary bg-tertiary flex flex-col gap-2.5 rounded-lg border p-4"
              role="status"
            >
              <div className="flex items-baseline justify-between gap-3 text-sm">
                <span className="font-medium">
                  {checking
                    ? 'Checking the API now…'
                    : `Next attempt in ${remaining}s`}
                </span>
                <span className="text-secondary font-mono text-xs">
                  attempt {attempt}
                </span>
              </div>
              <Progress className="h-1" value={pct} />
            </div>

            <div className="flex flex-wrap gap-2">
              <Button disabled={checking} onClick={() => void check()}>
                <RefreshCw aria-hidden="true" className="size-4" />
                Retry now
              </Button>
              <Button
                onClick={() => window.location.reload()}
                variant="outline"
              >
                Reload page
              </Button>
            </div>

            <div className="border-tertiary flex flex-col gap-3 border-t pt-4">
              <div className="flex items-center justify-between gap-3">
                <h2 className="text-secondary text-xs font-medium tracking-wider uppercase">
                  Diagnostics
                </h2>
                <Button
                  onClick={() => void copy(details)}
                  size="sm"
                  variant="ghost"
                >
                  {copied ? (
                    <Check aria-hidden="true" className="size-3.5" />
                  ) : (
                    <Copy aria-hidden="true" className="size-3.5" />
                  )}
                  {copied ? 'Copied' : 'Copy details'}
                </Button>
              </div>
              <dl className="grid grid-cols-1 gap-x-6 gap-y-3 text-[13px] sm:grid-cols-2">
                <div className="flex flex-col gap-0.5">
                  <dt className="text-secondary">Endpoint</dt>
                  <dd className="font-mono break-all">{endpoint}</dd>
                </div>
                <div className="flex flex-col gap-0.5">
                  <dt className="text-secondary">Last response</dt>
                  <dd className="text-danger font-mono">{lastResponse}</dd>
                </div>
                <div className="flex flex-col gap-0.5">
                  <dt className="text-secondary">Last successful contact</dt>
                  <dd>
                    {lastOkAt ? (
                      <RelativeTime value={lastOkAt} variant="long" />
                    ) : (
                      'None this session'
                    )}
                  </dd>
                </div>
              </dl>
            </div>
          </Card>

          <Alert title="Check recent edits" variant="warning">
            Changes made in the last few minutes may not have reached Imbi.
            Review them once the connection is back.
          </Alert>
        </div>
      </main>
    </div>,
    document.body,
  )
}

function delayFor(attempt: number): number {
  return RETRY_SCHEDULE[Math.min(attempt - 1, RETRY_SCHEDULE.length - 1)]
}
