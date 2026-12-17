import { type ReactNode, useId, useState } from 'react'

import { useAgentList } from '@/components/agents/agentQueries'
import {
  roleErrors,
  roleRows,
  RolesEditor,
  rolesOf,
  usePeople,
} from '@/components/agents/ticketAttributes'
import { DatePicker } from '@/components/ui/date-picker'
import { Input } from '@/components/ui/input'
import { RequiredAsterisk } from '@/components/ui/required-asterisk'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Textarea } from '@/components/ui/textarea'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useTeams } from '@/hooks/useOrgResources'
import type { Initiative, InitiativeWrite } from '@/types'

import { ChipsPicker, LevelPicker } from './parts'

type Draft = Required<
  Pick<
    InitiativeWrite,
    'assignees' | 'description' | 'key' | 'kind' | 'level' | 'name' | 'roles'
  >
> & { start_date: null | string; target_date: null | string }

const EMPTY: Draft = {
  assignees: { agents: [], people: [], teams: [] },
  description: '',
  key: '',
  kind: 'bounded',
  level: 'medium',
  name: '',
  roles: {},
  start_date: null,
  target_date: null,
}

const KEY = /^[A-Za-z][A-Za-z0-9]{1,9}$/

/** The form fields of an initiative, to make one or to change one. */
export function InitiativeForm({
  footer,
  id,
  initiative,
  onSubmit,
  orgSlug,
}: {
  /** The buttons. `ready`: the form is complete and, for a change, not
   * the same as the initiative. */
  footer: (ready: boolean) => ReactNode
  id?: string
  initiative?: Initiative
  onSubmit: (draft: Draft, before: Draft) => void
  orgSlug: string
}) {
  // The values when the form opened: a change by a different person does
  // not go into the patch.
  const [before] = useState(() => (initiative ? draftOf(initiative) : EMPTY))
  const [draft, setDraft] = useState<Draft>(before)
  const [roles, setRoles] = useState(() => roleRows(before.roles))
  const canWrite = useHasPermission('initiative:write', orgSlug)
  const canLevel = useHasPermission('initiative:level', orgSlug)
  const { data: teams = [] } = useTeams(orgSlug)
  const { data: agents = [] } = useAgentList(orgSlug)
  const { isError: peopleError, nameOf, people } = usePeople(orgSlug)
  const set = (change: Partial<Draft>) => setDraft({ ...draft, ...change })
  const assign = (change: Partial<Draft['assignees']>) =>
    set({ assignees: { ...draft.assignees, ...change } })
  const next: Draft = {
    ...draft,
    description: draft.description.trim(),
    key: draft.key.trim().toUpperCase(),
    name: draft.name.trim(),
    roles: rolesOf(roles),
    target_date: draft.kind === 'stream' ? null : draft.target_date,
  }
  const problem =
    draft.key && !KEY.test(next.key)
      ? 'A key has 2 to 10 letters and digits, and starts with a letter.'
      : next.start_date &&
          next.target_date &&
          next.target_date < next.start_date
        ? 'The target date is before the start date.'
        : undefined
  const ready =
    !!next.name &&
    !!next.key &&
    !problem &&
    (next.kind === 'stream' || !!next.target_date) &&
    roleErrors(roles).every((e) => !e) &&
    JSON.stringify(next) !== JSON.stringify(before)
  return (
    <form
      className="flex flex-col gap-4"
      id={id}
      onSubmit={(e) => {
        e.preventDefault()
        if (ready) onSubmit(next, before)
      }}
    >
      <div className="grid grid-cols-[minmax(0,1fr)_9rem] gap-3">
        <Field label="Name" required>
          {(fieldId) => (
            <Input
              disabled={!canWrite}
              id={fieldId}
              maxLength={200}
              onChange={(e) => set({ name: e.target.value })}
              value={draft.name}
            />
          )}
        </Field>
        <Field label="Key" required>
          {(fieldId) => (
            <Input
              className="font-mono uppercase"
              disabled={!canWrite}
              id={fieldId}
              maxLength={10}
              onChange={(e) => set({ key: e.target.value })}
              placeholder="CSLEAD"
              value={draft.key}
            />
          )}
        </Field>
      </div>
      <Field label="Description">
        {(fieldId) => (
          <Textarea
            className="min-h-24"
            disabled={!canWrite}
            id={fieldId}
            onChange={(e) => set({ description: e.target.value })}
            placeholder="The outcome, in Markdown"
            value={draft.description}
          />
        )}
      </Field>
      <div className="flex flex-wrap gap-x-6 gap-y-4">
        <Field
          hint={canLevel ? undefined : 'Needs initiative:level.'}
          label="Level"
        >
          {() => (
            <LevelPicker
              disabled={!canLevel}
              onChange={(level) => set({ level })}
              value={draft.level}
            />
          )}
        </Field>
        <Field
          hint={
            draft.kind === 'stream'
              ? 'A stream has no end.'
              : 'It ends, and has a target date.'
          }
          label="Kind"
        >
          {() => (
            <SegmentedControl
              ariaLabel="Kind"
              onValueChange={(v) => set({ kind: v as Draft['kind'] })}
              value={draft.kind}
            >
              <SegmentedControlItem disabled={!canWrite} value="bounded">
                Bounded
              </SegmentedControlItem>
              <SegmentedControlItem disabled={!canWrite} value="stream">
                Stream
              </SegmentedControlItem>
            </SegmentedControl>
          )}
        </Field>
        <Field label="Start">
          {(fieldId) => (
            <DatePicker
              disabled={!canWrite}
              id={fieldId}
              modal
              onChange={(v) => set({ start_date: v || null })}
              value={draft.start_date ?? ''}
            />
          )}
        </Field>
        {draft.kind === 'bounded' && (
          <Field label="Target" required>
            {(fieldId) => (
              <DatePicker
                disabled={!canWrite}
                id={fieldId}
                modal
                onChange={(v) => set({ target_date: v || null })}
                value={draft.target_date ?? ''}
              />
            )}
          </Field>
        )}
      </div>
      <Field hint="The teams that take the tickets." label="Teams">
        {(fieldId) => (
          <ChipsPicker
            disabled={!canWrite}
            id={fieldId}
            onChange={(v) => assign({ teams: v })}
            options={teams.map((t) => ({ label: t.name, value: t.slug }))}
            placeholder="Add a team"
            value={draft.assignees.teams ?? []}
          />
        )}
      </Field>
      <Field hint="The people who take the tickets." label="People">
        {(fieldId) => (
          <ChipsPicker
            disabled={!canWrite}
            id={fieldId}
            onChange={(v) => assign({ people: v })}
            options={people.map((p) => ({
              label: nameOf(p.email),
              value: p.email,
            }))}
            placeholder="Add a person"
            value={draft.assignees.people ?? []}
          />
        )}
      </Field>
      <Field hint="The agents that take the tickets." label="Agents">
        {(fieldId) => (
          <ChipsPicker
            disabled={!canWrite}
            id={fieldId}
            onChange={(v) => assign({ agents: v })}
            options={agents.map((a) => ({ label: a.name, value: a.slug }))}
            placeholder="Add an agent"
            value={draft.assignees.agents ?? []}
          />
        )}
      </Field>
      <Field hint="A ticket can replace a role with its own." label="Roles">
        {() => (
          <RolesEditor
            disabled={!canWrite}
            loadError={peopleError}
            onChange={setRoles}
            people={people}
            rows={roles}
          />
        )}
      </Field>
      {problem && (
        <p className="text-sm text-danger" role="alert">
          {problem}
        </p>
      )}
      {footer(ready)}
    </form>
  )
}

function draftOf(i: Initiative): Draft {
  return {
    assignees: {
      agents: i.assignees?.agents ?? [],
      people: i.assignees?.people ?? [],
      teams: i.assignees?.teams ?? [],
    },
    description: i.description,
    key: i.key,
    kind: i.kind,
    level: i.level,
    name: i.name,
    roles: i.roles ?? {},
    start_date: i.start_date ?? null,
    target_date: i.target_date ?? null,
  }
}

function Field({
  children,
  hint,
  label,
  required,
}: {
  children: (id: string) => ReactNode
  hint?: string
  label: string
  required?: boolean
}) {
  const id = useId()
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <label className="text-[13px] font-medium text-secondary" htmlFor={id}>
        {label}
        {required && (
          <>
            {' '}
            <RequiredAsterisk />
          </>
        )}
      </label>
      {children(id)}
      {hint && <span className="text-[12.5px] text-tertiary">{hint}</span>}
    </div>
  )
}
