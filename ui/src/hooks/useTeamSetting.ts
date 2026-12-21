import { useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'

/** A setting of a team with its own route: the stored value, a draft
 *  of the form, and the save. A save replaces the stored value. */
export function useTeamSetting<T, V>({
  get,
  orgSlug,
  queryKey,
  set,
}: {
  get: (signal: AbortSignal) => Promise<T>
  orgSlug: string
  queryKey: readonly unknown[]
  set: (value: V) => Promise<T>
}) {
  const queryClient = useQueryClient()
  const canUpdate = useHasPermission('team:update', orgSlug)
  const [draft, setDraft] = useState<null | string>(null)
  const query = useQuery({ queryFn: ({ signal }) => get(signal), queryKey })
  const save = useMutation({
    mutationFn: set,
    onError: (err: unknown) => toast.error(extractApiErrorDetail(err)),
    onSuccess: async (saved) => {
      // A read that started before the save must not put the old value back.
      await queryClient.cancelQueries({ queryKey })
      queryClient.setQueryData(queryKey, saved)
      setDraft(null)
    },
  })
  return { ...query, canUpdate, draft, save, setDraft }
}
