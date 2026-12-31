import { useEffect } from 'react'

import { useQueryClient } from '@tanstack/react-query'

import { apiUrl, refreshAccessToken } from '@/api/client'
import { connect, useRealtimeStore } from '@/lib/realtime'
import { useAuthStore } from '@/stores/authStore'

const socketUrl = () => {
  const url = new URL(apiUrl('/realtime'), window.location.href)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  return url.href
}

/** The one socket of the tab, while a person is signed in. */
export function RealtimeProvider() {
  const queryClient = useQueryClient()
  const signedIn = useAuthStore((s) => !!s.accessToken)
  // A page with no live data has nothing to show.
  const paused = useRealtimeStore((s) => s.paused && s.watching)
  useEffect(
    () =>
      signedIn
        ? connect({
            queryClient,
            refreshToken: refreshAccessToken,
            url: socketUrl(),
          })
        : undefined,
    [queryClient, signedIn],
  )
  if (!paused || !signedIn) return null
  return (
    <div
      className="border-tertiary bg-secondary text-secondary fixed bottom-3 left-3 z-50 rounded-md border px-3 py-1.5 text-xs"
      role="status"
    >
      Live updates are paused
    </div>
  )
}
