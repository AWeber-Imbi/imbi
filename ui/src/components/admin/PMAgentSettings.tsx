import { useId, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { getPmAgent, setPmAgent } from '@/api/endpoints'
import {
  isTicketLimit,
  PROPOSE_ONLY,
} from '@/components/initiatives/initiativeData'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import type { PMAgent } from '@/types'

// Not under the initiatives key: a ticket change does not change it.
const pmAgentKey = (orgSlug: string) => ['pm-agent', orgSlug]

/** The PM agent of the organization and its pause (ADR 0040). */
export function PMAgentSettings({ orgSlug }: { orgSlug: string }) {
  const { data, error, isPending, refetch } = useQuery({
    queryFn: ({ signal }) => getPmAgent(orgSlug, signal),
    queryKey: pmAgentKey(orgSlug),
  })
  if (isPending)
    return <p className="text-secondary text-sm">Loading the PM agent…</p>
  // A failed reload keeps the form, and its unsaved changes, on screen.
  if (!data)
    return (
      <Alert variant="danger">
        The PM agent setting did not load. {extractApiErrorDetail(error)}{' '}
        <Button onClick={() => void refetch()} size="sm" variant="outline">
          Retry
        </Button>
      </Alert>
    )
  // Keyed on the saved value, so that the form starts again from it.
  return <Form key={JSON.stringify(data)} orgSlug={orgSlug} saved={data} />
}

function Form({ orgSlug, saved }: { orgSlug: string; saved: PMAgent }) {
  const queryClient = useQueryClient()
  const onId = useId()
  const pauseId = useId()
  const proposeId = useId()
  const limitId = useId()
  // The PM agent and its pause are limits on agents: only a person.
  const canSet = useHasPermission('initiative:weights', orgSlug)
  // Off, no person sees a proposal before Imbi applies it.
  const canProcess = useHasPermission('initiative:process', orgSlug)
  const [value, setValue] = useState(saved)
  // The text of the limit: a blank limit is refused, not 0.
  const [limit, setLimit] = useState(String(saved.ticket_limit))
  const next = { ...value, ticket_limit: Number(limit) }
  const save = useMutation({
    mutationFn: (next: PMAgent) => setPmAgent(orgSlug, next),
    // A reload that started before the save must not replace its result.
    onMutate: () =>
      queryClient.cancelQueries({ queryKey: pmAgentKey(orgSlug) }),
    // The PUT returns what it saved.
    onSuccess: (data) => queryClient.setQueryData(pmAgentKey(orgSlug), data),
  })
  const disabled = !canSet || save.isPending
  const changed = JSON.stringify(next) !== JSON.stringify(saved)
  return (
    <section className="max-w-3xl space-y-3">
      <div>
        <h2 className="text-primary text-base font-medium">PM agent</h2>
        <p className="text-secondary mt-1 max-w-xl text-sm">
          Plans the initiatives. When paused, it gets no work, and tickets keep
          moving by the order of work and their processes.
        </p>
      </div>
      {(
        [
          [onId, 'On', 'enabled'],
          [pauseId, 'Paused', 'paused'],
          [proposeId, PROPOSE_ONLY, 'propose_only'],
        ] as const
      ).map(([id, label, field]) => (
        <div className="flex items-center gap-2" key={field}>
          <Switch
            checked={value[field]}
            disabled={disabled || (field === 'propose_only' && !canProcess)}
            id={id}
            onCheckedChange={(on) => setValue({ ...value, [field]: on })}
          />
          <label className="text-primary text-sm" htmlFor={id}>
            {label}
          </label>
        </div>
      ))}
      <div className="flex flex-col gap-1.5">
        <label className="text-primary text-sm" htmlFor={limitId}>
          Ticket limit
        </label>
        <Input
          className="w-32"
          disabled={disabled || !canProcess}
          id={limitId}
          max={1000}
          min={0}
          onChange={(e) => setLimit(e.target.value)}
          type="number"
          value={limit}
        />
        <span className="text-tertiary text-[12.5px]">
          The most open tickets that the PM agent made for an initiative with no
          limit of its own.
          {!canProcess &&
            ' Propose only and this limit need initiative:process.'}
        </span>
      </div>
      {save.error && (
        <Alert variant="danger">{extractApiErrorDetail(save.error)}</Alert>
      )}
      <Button
        disabled={disabled || !changed || !isTicketLimit(limit.trim())}
        onClick={() => save.mutate(next)}
        type="button"
      >
        {save.isPending ? 'Saving…' : 'Save PM agent'}
      </Button>
    </section>
  )
}
