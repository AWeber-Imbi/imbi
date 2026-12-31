import { useId, useState } from 'react'

import { useNavigate } from 'react-router-dom'

import {
  addInitiativeDependency,
  patchInitiative,
  removeInitiativeDependency,
} from '@/api/endpoints'
import { useAgentList } from '@/components/agents/agentQueries'
import { SlackChannelPicker } from '@/components/SlackChannelPicker'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { ChipsPicker } from '@/components/ui/chips-picker'
import { Combobox } from '@/components/ui/combobox'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { useHasPermission } from '@/hooks/useHasPermission'
import { buildDiffPatch } from '@/lib/json-patch'
import { TIMEZONES } from '@/lib/timezones'
import type { Initiative, PatchOperation } from '@/types'

import {
  initiativePath,
  isTicketLimit,
  PROPOSE_ONLY,
  useInitiativeMutation,
  useInitiatives,
} from './initiativeData'
import { InitiativeForm } from './InitiativeForm'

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
  approver_agent: i.approval?.agent ?? '',
  approver_role: i.approval?.role ?? '',
  auto_approve: i.auto_approve,
  cadence_limit: i.cadence?.limit.toString() ?? '',
  cadence_per: i.cadence?.per ?? 'day',
  cadence_timezone:
    i.cadence?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone,
  daily_digest: i.daily_digest,
  propose_only: i.propose_only,
  slack_channel: i.slack_channel ?? '',
  spending_cap: i.spending_cap ?? '',
  ticket_limit: i.ticket_limit?.toString() ?? '',
})

type LimitField = 'slack_channel' | 'spending_cap' | 'ticket_limit'

/** Who decides the proposals of the PM agent. */
function Approvers({
  agent,
  disabled,
  onChange,
  orgSlug,
  role,
  roles,
}: {
  agent: string
  disabled: boolean
  onChange: (change: {
    approver_agent?: string
    approver_role?: string
  }) => void
  orgSlug: string
  role: string
  /** The roles of the initiative. */
  roles: Initiative['roles']
}) {
  const agentId = useId()
  const roleId = useId()
  const { data: agents = [] } = useAgentList(orgSlug)
  // The saved role stays an option when the initiative no longer has it.
  const names = [
    ...new Set([...Object.keys(roles ?? {}), role].filter(Boolean)),
  ]
  return (
    <div className="flex flex-col gap-1.5">
      <div className="grid grid-cols-2 gap-3">
        <div className="flex flex-col gap-1.5">
          <label
            className="text-secondary text-[13px] font-medium"
            htmlFor={roleId}
          >
            Approver role
          </label>
          <Combobox
            disabled={disabled}
            id={roleId}
            onChange={(v) => onChange({ approver_role: v })}
            options={[
              { label: 'No role', value: '' },
              ...names.map((r) => ({ label: r, value: r })),
            ]}
            value={role}
          />
        </div>
        <div className="flex flex-col gap-1.5">
          <label
            className="text-secondary text-[13px] font-medium"
            htmlFor={agentId}
          >
            Approver agent
          </label>
          <Combobox
            disabled={disabled}
            id={agentId}
            onChange={(v) => onChange({ approver_agent: v })}
            options={[
              { label: 'No agent', value: '' },
              ...agents.map((a) => ({ label: a.name, value: a.slug })),
              // The saved agent stays an option when the list does not have it.
              ...(agent && !agents.some((a) => a.slug === agent)
                ? [{ label: agent, value: agent }]
                : []),
            ]}
            value={agent}
          />
        </div>
      </div>
      <span className="text-tertiary text-[12.5px]">
        The person in the approver role decides the proposals of the PM agent.
        With no person in that role, a person with initiative:process decides.
        With no role and no agent, Imbi applies them at once, unless{' '}
        {PROPOSE_ONLY} is on here or for the organization. With Auto-approve
        proposals on, Imbi always applies them at once. The approver agent does
        not decide proposals yet. It answers agent requests when Agents answer
        requests is on.
      </span>
    </div>
  )
}

/** The most tickets that the PM agent creates in a day or a week. */
function CadenceFields({
  disabled,
  invalid,
  limit,
  onChange,
  per,
  timezone,
}: {
  disabled: boolean
  invalid: boolean
  limit: string
  onChange: (change: {
    cadence_limit?: string
    cadence_per?: 'day' | 'week'
    cadence_timezone?: string
  }) => void
  per: 'day' | 'week'
  timezone: string
}) {
  const limitId = useId()
  const perId = useId()
  const zoneId = useId()
  const label = 'text-secondary text-[13px] font-medium'
  return (
    <div className="flex flex-col gap-1.5">
      <div className="grid grid-cols-3 gap-3">
        <div className="flex flex-col gap-1.5">
          <label className={label} htmlFor={limitId}>
            Cadence
          </label>
          <Input
            disabled={disabled}
            id={limitId}
            inputMode="numeric"
            onChange={(e) => onChange({ cadence_limit: e.target.value })}
            placeholder="No cadence"
            value={limit}
          />
        </div>
        <div className="flex flex-col gap-1.5">
          <label className={label} htmlFor={perId}>
            Per
          </label>
          <Combobox
            disabled={disabled}
            id={perId}
            onChange={(v) => onChange({ cadence_per: v as 'day' | 'week' })}
            options={[
              { label: 'Day', value: 'day' },
              { label: 'Week', value: 'week' },
            ]}
            value={per}
          />
        </div>
        <div className="flex flex-col gap-1.5">
          <label className={label} htmlFor={zoneId}>
            Time zone
          </label>
          <Input
            disabled={disabled}
            id={zoneId}
            list={`${zoneId}-list`}
            onChange={(e) => onChange({ cadence_timezone: e.target.value })}
            value={timezone}
          />
          <datalist id={`${zoneId}-list`}>
            {TIMEZONES.map((z) => (
              <option key={z} value={z} />
            ))}
          </datalist>
        </div>
      </div>
      <span className="text-tertiary text-[12.5px]">
        The most tickets that the PM agent creates in a day or a week. Open
        tickets do not stop the next one.
      </span>
      {invalid && (
        <p className="text-danger text-xs" role="alert">
          The cadence is a whole number from 1 to 100, with a time zone.
        </p>
      )}
    </div>
  )
}

function LimitFields({
  disabled,
  draft,
  invalid,
  onChange,
  orgSlug,
}: {
  disabled: boolean
  draft: Record<LimitField, string>
  invalid: boolean
  onChange: (change: Partial<Record<LimitField, string>>) => void
  orgSlug: string
}) {
  const fields = [
    ['spending_cap', 'Spending cap (USD)', 'No cap', 'Agent and PM cost.'],
    [
      'ticket_limit',
      'Ticket limit',
      'The limit of the org',
      'Open tickets that the PM agent made.',
    ],
  ] as const
  return (
    <>
      <div className="grid grid-cols-3 gap-3">
        {fields.map(([field, label, placeholder, hint]) => (
          <label className="flex flex-col gap-1.5" key={field}>
            <span className="text-secondary text-[13px] font-medium">
              {label}
            </span>
            <Input
              disabled={disabled}
              inputMode="decimal"
              onChange={(e) => onChange({ [field]: e.target.value })}
              placeholder={placeholder}
              value={draft[field]}
            />
            <span className="text-tertiary text-[12.5px]">{hint}</span>
          </label>
        ))}
        <div className="flex flex-col gap-1.5">
          <label
            className="text-secondary text-[13px] font-medium"
            htmlFor="initiative-slack-channel"
          >
            Slack channel
          </label>
          <SlackChannelPicker
            disabled={disabled}
            id="initiative-slack-channel"
            onChange={(slack_channel) => onChange({ slack_channel })}
            orgSlug={orgSlug}
            placeholder="No digest"
            value={draft.slack_channel}
          />
          <span className="text-tertiary text-[12.5px]">
            Gets the daily digest. Type the ID of a private channel.
          </span>
        </div>
      </div>
      {invalid && (
        <p className="text-danger text-xs" role="alert">
          The cap is a number of dollars below 100,000,000, with at most 6
          decimal places. The limit is a whole number from 0 to 1000. Leave a
          field blank for none.
        </p>
      )}
    </>
  )
}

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
  const cadenceInvalid =
    draft.cadence_limit.trim() !== '' &&
    (!/^([1-9]\d?|100)$/.test(draft.cadence_limit.trim()) ||
      !draft.cadence_timezone.trim())
  const invalid =
    cadenceInvalid ||
    // The API takes a cap below 10^8 with at most 6 decimal places.
    !/^(\d{1,8}(\.\d{1,6})?)?$/.test(draft.spending_cap.trim()) ||
    (draft.ticket_limit.trim() !== '' &&
      !isTicketLimit(draft.ticket_limit.trim()))
  const save = useInitiativeMutation(orgSlug, (operations: PatchOperation[]) =>
    patchInitiative(orgSlug, initiative.key, operations),
  )
  // A blank field is null: no cap, the limit of the org, no digest.
  const value = (d: typeof draft) => ({
    agents_answer_requests: d.agents_answer_requests,
    auto_approve: d.auto_approve,
    cadence: d.cadence_limit.trim()
      ? {
          limit: Number(d.cadence_limit),
          per: d.cadence_per,
          timezone: d.cadence_timezone.trim(),
        }
      : null,
    daily_digest: d.daily_digest,
    propose_only: d.propose_only,
    slack_channel: d.slack_channel.trim() || null,
    spending_cap: d.spending_cap.trim() || null,
    ticket_limit: d.ticket_limit.trim() ? Number(d.ticket_limit) : null,
  })
  const approval = (d: typeof draft) => ({
    agent: d.approver_agent || null,
    role: d.approver_role || null,
  })
  // Each approver field has its own path: a save of the role does not
  // send back an agent that a different person changed.
  const operations = [
    ...buildDiffPatch(value(before), value(draft)),
    ...buildDiffPatch(approval(before), approval(draft)).map((op) => ({
      ...op,
      path: `/approval${op.path}`,
    })),
  ]
  const disabled = !canProcess || save.isPending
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
      <SwitchRow
        checked={draft.auto_approve}
        disabled={disabled}
        label={'Auto-approve proposals'}
        onChange={(on) => setDraft({ ...draft, auto_approve: on })}
        warning="Imbi applies each proposal of the PM agent at once. No person or agent reviews it, even when Propose only is on for the organization."
      />
      <SwitchRow
        checked={draft.propose_only}
        disabled={disabled || draft.auto_approve}
        label={PROPOSE_ONLY}
        onChange={(on) => setDraft({ ...draft, propose_only: on })}
      />
      <Approvers
        agent={draft.approver_agent}
        disabled={disabled}
        onChange={(change) => setDraft({ ...draft, ...change })}
        orgSlug={orgSlug}
        role={draft.approver_role}
        roles={initiative.roles}
      />
      <SwitchRow
        checked={draft.agents_answer_requests}
        disabled={disabled}
        label={'Agents answer requests'}
        onChange={(on) => setDraft({ ...draft, agents_answer_requests: on })}
        warning="The approver agent, else the person in the approver role, then answers the requests of agents. With no agent and no role, Imbi approves an approval request at once."
      />
      <CadenceFields
        disabled={disabled}
        invalid={cadenceInvalid}
        limit={draft.cadence_limit}
        onChange={(change) => setDraft({ ...draft, ...change })}
        per={draft.cadence_per}
        timezone={draft.cadence_timezone}
      />
      <LimitFields
        disabled={disabled}
        draft={draft}
        invalid={invalid && !cadenceInvalid}
        onChange={(change) => setDraft({ ...draft, ...change })}
        orgSlug={orgSlug}
      />
      <SwitchRow
        checked={draft.daily_digest}
        disabled={disabled}
        label={'Post the daily digest to Slack'}
        onChange={(on) => setDraft({ ...draft, daily_digest: on })}
      />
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

/** A switch with its label, and a warning under it. */
function SwitchRow({
  checked,
  disabled,
  label,
  onChange,
  warning,
}: {
  checked: boolean
  disabled: boolean
  label: string
  onChange: (on: boolean) => void
  warning?: string
}) {
  const id = useId()
  return (
    <div className={`flex gap-2 ${warning ? 'items-start' : 'items-center'}`}>
      <Switch
        checked={checked}
        className={warning ? 'mt-0.5' : undefined}
        disabled={disabled}
        id={id}
        onCheckedChange={onChange}
      />
      <label className="text-primary text-sm" htmlFor={id}>
        {label}
        {warning && (
          <span className="text-warning block text-[12.5px]">{warning}</span>
        )}
      </label>
    </div>
  )
}
