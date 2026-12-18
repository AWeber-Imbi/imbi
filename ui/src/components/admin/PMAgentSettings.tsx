import { useId, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { getPmAgent, setPmAgent } from '@/api/endpoints'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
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
  // The PM agent and its pause are limits on agents: only a person.
  const canSet = useHasPermission('initiative:weights', orgSlug)
  const [value, setValue] = useState(saved)
  const save = useMutation({
    mutationFn: (next: PMAgent) => setPmAgent(orgSlug, next),
    // A reload that started before the save must not replace its result.
    onMutate: () =>
      queryClient.cancelQueries({ queryKey: pmAgentKey(orgSlug) }),
    // The PUT returns what it saved.
    onSuccess: (data) => queryClient.setQueryData(pmAgentKey(orgSlug), data),
  })
  const disabled = !canSet || save.isPending
  const changed =
    value.enabled !== saved.enabled || value.paused !== saved.paused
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
        ] as const
      ).map(([id, label, field]) => (
        <div className="flex items-center gap-2" key={field}>
          <Switch
            checked={value[field]}
            disabled={disabled}
            id={id}
            onCheckedChange={(on) => setValue({ ...value, [field]: on })}
          />
          <label className="text-primary text-sm" htmlFor={id}>
            {label}
          </label>
        </div>
      ))}
      {save.error && (
        <Alert variant="danger">{extractApiErrorDetail(save.error)}</Alert>
      )}
      <Button
        disabled={disabled || !changed}
        onClick={() => save.mutate(value)}
        type="button"
      >
        {save.isPending ? 'Saving…' : 'Save PM agent'}
      </Button>
    </section>
  )
}
