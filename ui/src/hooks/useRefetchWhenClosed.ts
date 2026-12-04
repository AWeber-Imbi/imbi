import { useEffect, useRef } from 'react'

import { type QueryKey, useQueryClient } from '@tanstack/react-query'

/** Fetch one last time when a polled phase closes, so the rows are final. */
export function useRefetchWhenClosed(
  open: boolean,
  queryKey: QueryKey,
  refetch: () => unknown,
) {
  const queryClient = useQueryClient()
  const wasOpen = useRef(open)
  useEffect(() => {
    // A request in flight can start before the phase closes, and refetch
    // reuses it when there is no data. Cancel it, so refetch starts a new one.
    if (wasOpen.current && !open)
      void queryClient
        .cancelQueries({ exact: true, queryKey })
        .then(() => refetch())
    wasOpen.current = open
  }, [open, queryClient, queryKey, refetch])
}
