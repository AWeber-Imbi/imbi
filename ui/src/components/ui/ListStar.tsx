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

/** The pending refetch of each list, by scope prefix. Shared by all rows. */
const refetchTimers = new Map<string, ReturnType<typeof setTimeout>>()

/** One click, bound to the list and the request of that click. */
interface Toggle {
  key: QueryKey
  send: () => Promise<unknown>
  value: boolean
}

/**
 * Toggles the caller's star on one row of a cached list. Optimistic:
 * flips `starred` in the cache at once and puts it back if the request
 * fails.
 */
export function ListStar<K extends string, T extends StarRow<K>>(
  props: ListStarProps<K, T>,
) {
  // A new list key mounts a new mutation observer. The old observer
  // would give its queued toggle the new scope, but the mutation queue
  // keeps that toggle indexed under the old scope, so it never runs.
  return <ListStarButton key={JSON.stringify(props.queryKey)} {...props} />
}

function ListStarButton<K extends string, T extends StarRow<K>>({
  idKey,
  queryKey,
  row,
  star,
  unstar,
}: ListStarProps<K, T>) {
  const { name, starred } = row
  const id = row[idKey]
  const queryClient = useQueryClient()
  const prefixOf = (key: QueryKey) => `star:${JSON.stringify(key)}:`
  const scopePrefix = prefixOf(queryKey)
  const setStarred = (key: QueryKey, value: boolean) =>
    queryClient.setQueryData<T[]>(key, (list) =>
      list?.map((r) => (r[idKey] === id ? { ...r, starred: value } : r)),
    )
  const mutation = useMutation({
    // The request and the list key come from the click. A queued request
    // that reads them later can target another organization after a
    // rerender.
    mutationFn: ({ send }: Toggle) => send(),
    // Flip back only this row: a snapshot restore would also undo
    // stars toggled on other rows meanwhile.
    onError: (error, { key, value }) => {
      setStarred(key, !value)
      toast.error(`Failed to update the star: ${extractApiErrorDetail(error)}`)
    },
    onMutate: async ({ key, value }) => {
      // An in-flight list fetch would land after the flip and undo it.
      await queryClient.cancelQueries({ queryKey: key })
      setStarred(key, value)
    },
    // When the last star toggle on this list settles, refetch the list
    // so the cache shows the server state: rollbacks of several failed
    // toggles, or a fetch that started during a request, can leave a
    // wrong value. Count all rows, because the shared list response can
    // undo a flip on a different row that is still pending.
    // This mutation is still pending during onSettled, and two toggles
    // can settle together. Count after a macrotask, when each settled
    // toggle has left the pending state, so the last one always sees 0.
    // A later settle replaces the timer, so toggles that settle together
    // cause one refetch.
    onSettled: (_data, _error, { key }) => {
      const prefix = prefixOf(key)
      clearTimeout(refetchTimers.get(prefix))
      refetchTimers.set(
        prefix,
        setTimeout(() => {
          refetchTimers.delete(prefix)
          if (
            queryClient.isMutating({
              predicate: (m) =>
                String(m.options.scope?.id ?? '').startsWith(prefix),
            }) === 0
          ) {
            void queryClient.invalidateQueries({ queryKey: key })
          }
        }, 0),
      )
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
        mutation.mutate({
          key: queryKey,
          send: starred ? () => unstar(id) : () => star(id),
          value: !starred,
        })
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
