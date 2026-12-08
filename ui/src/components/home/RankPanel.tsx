import { Fragment, useState } from 'react'

import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { rankTicket, unrankTicket } from '@/api/endpoints'
import {
  errorMessage,
  useTicketMutation,
} from '@/components/agents/taskQueries'
import { Button } from '@/components/ui/button'
import { queryKeys } from '@/lib/queryKeys'
import type { TicketTodoItem } from '@/types'

import { useBacklog } from './queries'
import { defaultSlot } from './todoMath'

/**
 * Rank a Go / no-go ticket in the caller's backlog: the ranked tickets
 * they own or are assigned, in rank order. Ranks are org-wide, so the
 * ticket goes right after the ticket above its slot.
 */
export function RankPanel({
  me,
  onClose,
  orgSlug,
  t,
}: {
  me: string
  onClose: () => void
  orgSlug: string
  t: TicketTodoItem
}) {
  const { data, error } = useBacklog(orgSlug, true)
  const [picked, setPicked] = useState<null | number>(null)
  const rank = useTicketMutation(orgSlug, t.short_id, (after: null | string) =>
    rankTicket(orgSlug, t.short_id, after),
  )
  const mine = (e?: null | string) => !!e && e.toLowerCase() === me
  // ponytail: owned-or-assigned is filtered here; the list API has no
  // such filter.
  const backlog = (data ?? [])
    .filter(
      (b) =>
        b.backlog_rank != null &&
        b.short_id !== t.short_id &&
        (mine(b.owner) || mine(b.assignee)),
    )
    .sort((a, b) => (a.backlog_rank ?? 0) - (b.backlog_rank ?? 0))
  const slot = picked ?? defaultSlot(backlog, t.priority)
  const failure = rank.error ?? error
  const queryClient = useQueryClient()
  const submit = (at: number) =>
    rank.mutate(at === 0 ? null : backlog[at - 1].short_id, {
      onSuccess: () => {
        onClose()
        // Undo removes only this ticket's rank; it goes back to Go / no-go.
        toast(`${t.short_id} ranked #${at + 1} in your backlog`, {
          action: {
            label: 'Undo',
            onClick: () =>
              void unrankTicket(orgSlug, t.short_id)
                .then(() =>
                  queryClient.invalidateQueries({
                    queryKey: queryKeys.tickets(orgSlug),
                  }),
                )
                .catch((e: unknown) => toast.error(errorMessage(e as Error))),
          },
        })
      },
    })

  const target = (
    <li className="border-amber-border bg-primary my-1 grid grid-cols-[34px_64px_minmax(0,1fr)_70px] items-center gap-x-2.5 rounded-lg border-[1.5px] border-dashed py-1.5 text-sm">
      <span className="text-amber-text text-right font-medium tabular-nums">
        {slot + 1}
      </span>
      <span className="font-mono text-xs font-medium">{t.short_id}</span>
      <span className="truncate font-medium">{t.title}</span>
      <span className="text-secondary">{t.priority}</span>
    </li>
  )
  const gap = (at: number) => (
    <li>
      <button
        aria-label={`Rank at #${at + 1}`}
        className="block h-3 w-full cursor-pointer"
        onClick={() => setPicked(at)}
        type="button"
      >
        <span className="bg-tertiary ml-11 block h-px" />
      </button>
    </li>
  )

  return (
    <div
      aria-label={`Rank ${t.short_id} in your backlog`}
      className="border-amber-border flex flex-wrap items-start gap-x-12 gap-y-6 border-t pt-3.5"
      id={`rank-${t.short_id}`}
      role="group"
    >
      <div className="text-secondary flex flex-[0_1_300px] flex-col gap-2.5 text-[13.5px]">
        <p className="text-overline text-amber-text uppercase">
          Rank {t.short_id}
        </p>
        <p>
          Ranked tickets are accepted work, in the order your team picks them
          up. Choose where {t.short_id} goes.
        </p>
        <p className="text-tertiary">
          Your backlog: tickets you own or are assigned. Ranks are org-wide, so{' '}
          {t.short_id} goes right after the ticket above it.
        </p>
        <div className="mt-1.5 flex flex-wrap gap-1.5">
          <Button
            disabled={rank.isPending || !data}
            onClick={() => submit(slot)}
          >
            Rank at #{slot + 1}
          </Button>
          <Button
            disabled={rank.isPending}
            onClick={() => submit(0)}
            variant="outline"
          >
            Rank first
          </Button>
          <Button onClick={onClose} variant="ghost">
            Cancel
          </Button>
        </div>
        {failure && (
          <p className="text-danger text-xs" role="alert">
            {errorMessage(failure)}
          </p>
        )}
      </div>
      <ol
        aria-label="Your ranked backlog"
        className="flex min-w-0 flex-[1_1_560px] flex-col"
      >
        {!data ? (
          <li className="text-tertiary text-sm">Loading…</li>
        ) : (
          <>
            {slot === 0 ? target : gap(0)}
            {backlog.map((b, i) => (
              <Fragment key={b.short_id}>
                <li className="grid grid-cols-[34px_64px_minmax(0,1fr)_70px] items-center gap-x-2.5 py-1.5 text-sm">
                  <span className="text-tertiary text-right tabular-nums">
                    {i + 1 + (i >= slot ? 1 : 0)}
                  </span>
                  <span className="text-secondary font-mono text-xs">
                    {b.short_id}
                  </span>
                  <span className="truncate">{b.title}</span>
                  <span className="text-secondary">{b.priority}</span>
                </li>
                {slot === i + 1 ? target : gap(i + 1)}
              </Fragment>
            ))}
          </>
        )}
      </ol>
    </div>
  )
}
