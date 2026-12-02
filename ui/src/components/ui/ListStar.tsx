import {
  type QueryKey,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query'
import { Star } from 'lucide-react'
import { toast } from 'sonner'

import { extractApiErrorDetail } from '@/lib/apiError'
import { cn } from '@/lib/utils'

interface ListStarProps<K extends string, T extends StarRow<K>> {
  /** The field that identifies a row of the cached list. */
  idKey: K
  /** The cached list that holds the row's `starred`. */
  queryKey: QueryKey
  row: T
  /** PUT the star of the row with this id. */
  star: (id: string) => Promise<unknown>
  /** DELETE the star of the row with this id. */
  unstar: (id: string) => Promise<unknown>
}

type StarRow<K extends string> = Record<K, string> & {
  name: string
  starred: boolean
}

/**
 * Toggles the caller's star on one row of a cached list. Optimistic:
 * flips `starred` in the cache at once and puts it back if the request
 * fails.
 */
export function ListStar<K extends string, T extends StarRow<K>>({
  idKey,
  queryKey,
  row,
  star,
  unstar,
}: ListStarProps<K, T>) {
  const { name, starred } = row
  const id = row[idKey]
  const queryClient = useQueryClient()
  const scopePrefix = `star:${JSON.stringify(queryKey)}:`
  const setStarred = (value: boolean) =>
    queryClient.setQueryData<T[]>(queryKey, (list) =>
      list?.map((r) => (r[idKey] === id ? { ...r, starred: value } : r)),
    )
  const mutation = useMutation({
    mutationFn: (value: boolean) => (value ? star(id) : unstar(id)),
    // Flip back only this row: a snapshot restore would also undo
    // stars toggled on other rows meanwhile.
    onError: (error, value) => {
      setStarred(!value)
      toast.error(`Failed to update the star: ${extractApiErrorDetail(error)}`)
    },
    onMutate: async (value) => {
      // An in-flight list fetch would land after the flip and undo it.
      await queryClient.cancelQueries({ queryKey })
      setStarred(value)
    },
    // When the last star toggle on this list settles, refetch the list
    // so the cache shows the server state: rollbacks of several failed
    // toggles, or a fetch that started during a request, can leave a
    // wrong value. Count all rows, because the shared list response can
    // undo a flip on a different row that is still pending.
    // This mutation is still pending here, so a count of 1 means last.
    onSettled: () => {
      if (
        queryClient.isMutating({
          predicate: (m) =>
            String(m.options.scope?.id ?? '').startsWith(scopePrefix),
        }) === 1
      ) {
        void queryClient.invalidateQueries({ queryKey })
      }
    },
    // Rapid toggles run in order, so a slow PUT cannot land after the
    // DELETE that followed it.
    scope: { id: scopePrefix + id },
  })
  const label = `${starred ? 'Unstar' : 'Star'} ${name}`
  return (
    <button
      aria-label={label}
      aria-pressed={starred}
      className="text-tertiary hover:text-amber-text relative z-10 shrink-0"
      onClick={(e) => {
        e.preventDefault()
        e.stopPropagation()
        mutation.mutate(!starred)
      }}
      title={label}
      type="button"
    >
      <Star
        className={cn('size-3.5', starred && 'text-amber-text fill-current')}
      />
    </button>
  )
}
