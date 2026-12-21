import { useId, useState } from 'react'

import { useNavigate } from 'react-router-dom'

import {
  addInitiativeDependency,
  patchInitiative,
  removeInitiativeDependency,
} from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { useHasPermission } from '@/hooks/useHasPermission'
import { buildDiffPatch } from '@/lib/json-patch'
import type { Initiative, PatchOperation } from '@/types'

import {
  initiativePath,
  isTicketLimit,
  PROPOSE_ONLY,
  useInitiativeMutation,
  useInitiatives,
} from './initiativeData'
import { InitiativeForm } from './InitiativeForm'
import { ChipsPicker } from './parts'

/** Change the fields of an initiative, and what it waits on. */
export function InitiativeSettings({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const navigate = useNavigate()
  const [saved, setSaved] = useState(initiative)
  const save = useInitiativeMutation(orgSlug, (operations: PatchOperation[]) =>
    patchInitiative(orgSlug, initiative.key, operations),
  )
  return (
    <div className="flex max-w-3xl flex-col gap-6">
      <Card className="p-5">
        <InitiativeForm
          footer={(ready) => (
            <div className="flex justify-end">
              <Button disabled={!ready || save.isPending} type="submit">
                {save.isPending ? 'Saving…' : 'Save changes'}
              </Button>
            </div>
          )}
          initiative={saved}
          // A saved change opens the form again from the saved values.
          key={saved.updated_at}
          onSubmit={(draft, before) =>
            save.mutate(buildDiffPatch(before, draft), {
              onSuccess: (next) => {
                setSaved(next)
                // A new key is a new address.
                if (next.key !== initiative.key)
                  navigate(initiativePath(next.key, 'settings'), {
                    replace: true,
                  })
              },
            })
          }
          orgSlug={orgSlug}
        />
      </Card>
      <WaitsOn initiative={initiative} orgSlug={orgSlug} />
      <PMLimits initiative={initiative} orgSlug={orgSlug} />
    </div>
  )
}

function WaitsOn({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const canWrite = useHasPermission('initiative:write', orgSlug)
  const { data: all = [] } = useInitiatives(orgSlug)
  const value = initiative.depends_on.map((i) => i.key)
  const change = useInitiativeMutation(orgSlug, (next: string[]) => {
    const added = next.find((key) => !value.includes(key))
    const removed = value.find((key) => !next.includes(key))
    return added
      ? addInitiativeDependency(orgSlug, initiative.key, added)
      : removeInitiativeDependency(orgSlug, initiative.key, removed ?? '')
  })
  return (
    <Card className="flex flex-col gap-2 p-5">
      <label className="text-primary text-sm font-medium" htmlFor="waits-on">
        Waits on
      </label>
      <p className="text-tertiary text-[12.5px]">
        Until these are done, the PM agent makes no implementation tickets for
        this initiative.
      </p>
      <ChipsPicker
        disabled={!canWrite || change.isPending}
        id="waits-on"
        onChange={(next) => change.mutate(next)}
        options={all
          .filter((i) => i.key !== initiative.key)
          .map((i) => ({ label: `${i.name} (${i.key})`, value: i.key }))}
        placeholder="Add an initiative"
        value={value}
      />
    </Card>
  )
}

const limitsOf = (i: Initiative) => ({
  agents_answer_requests: i.agents_answer_requests,
  propose_only: i.propose_only,
  slack_channel: i.slack_channel ?? '',
  spending_cap: i.spending_cap ?? '',
  ticket_limit: i.ticket_limit?.toString() ?? '',
})

/** The limits on the PM agent for the initiative (ADR 0040). They need
 * `initiative:process`, as the process does. */
function PMLimits({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const canProcess = useHasPermission('initiative:process', orgSlug)
  // The values that the draft started from: a refetch does not change
  // them, so the patch has only the fields that the person changed. No
  // remount after a save, so the other card keeps its edits.
  const [before, setBefore] = useState(() => limitsOf(initiative))
  const [draft, setDraft] = useState(before)
  const invalid =
    // The API takes a cap below 10^8 with at most 6 decimal places.
    !/^(\d{1,8}(\.\d{1,6})?)?$/.test(draft.spending_cap.trim()) ||
    (draft.ticket_limit.trim() !== '' &&
      !isTicketLimit(draft.ticket_limit.trim()))
  const id = useId()
  const answerId = useId()
  const save = useInitiativeMutation(orgSlug, (operations: PatchOperation[]) =>
    patchInitiative(orgSlug, initiative.key, operations),
  )
  // A blank field is null: no cap, the limit of the org, no digest.
  const value = (d: typeof draft) => ({
    agents_answer_requests: d.agents_answer_requests,
    propose_only: d.propose_only,
    slack_channel: d.slack_channel.trim() || null,
    spending_cap: d.spending_cap.trim() || null,
    ticket_limit: d.ticket_limit.trim() ? Number(d.ticket_limit) : null,
  })
  const operations = buildDiffPatch(value(before), value(draft))
  const disabled = !canProcess || save.isPending
  const fields = [
    ['spending_cap', 'Spending cap (USD)', 'No cap', 'Agent and PM cost.'],
    [
      'ticket_limit',
      'Ticket limit',
      'The limit of the org',
      'Open tickets that the PM agent made.',
    ],
    [
      'slack_channel',
      'Slack channel ID',
      'No digest',
      'Gets the daily digest, such as C0123456789.',
    ],
  ] as const
  return (
    <Card className="flex flex-col gap-4 p-5">
      <div>
        <h2 className="text-primary text-sm font-medium">PM agent</h2>
        <p className="text-tertiary text-[12.5px]">
          {canProcess
            ? 'Limits on the PM agent for this initiative.'
            : 'Needs initiative:process.'}
        </p>
      </div>
      <div className="flex items-center gap-2">
        <Switch
          checked={draft.propose_only}
          disabled={disabled}
          id={id}
          onCheckedChange={(on) => setDraft({ ...draft, propose_only: on })}
        />
        <label className="text-primary text-sm" htmlFor={id}>
          {PROPOSE_ONLY}
        </label>
      </div>
      <div className="flex items-start gap-2">
        <Switch
          checked={draft.agents_answer_requests}
          className="mt-0.5"
          disabled={disabled}
          id={answerId}
          onCheckedChange={(on) =>
            setDraft({ ...draft, agents_answer_requests: on })
          }
        />
        <label className="text-primary text-sm" htmlFor={answerId}>
          Agents answer requests
          <span className="text-warning block text-[12.5px]">
            The approver agent, else the person in the approver role, then
            answers the requests of agents. With no agent and no role, Imbi
            approves an approval request at once.
          </span>
        </label>
      </div>
      <div className="grid grid-cols-3 gap-3">
        {fields.map(([field, label, placeholder, hint]) => (
          <label className="flex flex-col gap-1.5" key={field}>
            <span className="text-secondary text-[13px] font-medium">
              {label}
            </span>
            <Input
              disabled={disabled}
              inputMode={field === 'slack_channel' ? undefined : 'decimal'}
              onChange={(e) => setDraft({ ...draft, [field]: e.target.value })}
              placeholder={placeholder}
              value={draft[field]}
            />
            <span className="text-tertiary text-[12.5px]">{hint}</span>
          </label>
        ))}
      </div>
      {invalid && (
        <p className="text-danger text-xs" role="alert">
          The cap is a number of dollars below 100,000,000, with at most 6
          decimal places. The limit is a whole number from 0 to 1000. Leave a
          field blank for none.
        </p>
      )}
      {canProcess && (
        <Button
          className="self-end"
          disabled={!operations.length || invalid || save.isPending}
          onClick={() =>
            save.mutate(operations, { onSuccess: () => setBefore(draft) })
          }
          type="button"
        >
          {save.isPending ? 'Saving…' : 'Save PM agent'}
        </Button>
      )}
    </Card>
  )
}
