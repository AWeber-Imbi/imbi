import { useId, useState } from 'react'

import { Link } from 'react-router-dom'

import { arraySwap } from '@dnd-kit/sortable'
import { ArrowDown, ArrowUp, Plus, X } from 'lucide-react'

import { patchInitiative } from '@/api/endpoints'
import { useAgentList } from '@/components/agents/agentQueries'
import { normalizeLabel } from '@/components/agents/ticketAttributes'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { Combobox } from '@/components/ui/combobox'
import { Input } from '@/components/ui/input'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Textarea } from '@/components/ui/textarea'
import { useDirtyState } from '@/hooks/useDirtyState'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useEnvironments, useTeams } from '@/hooks/useOrgResources'
import { extractApiErrorDetail } from '@/lib/apiError'
import { buildDiffPatch } from '@/lib/json-patch'
import { projectPath } from '@/lib/project-path'
import { slugify } from '@/lib/utils'
import type {
  Initiative,
  InitiativeStage,
  MergeCheck,
  PatchOperation,
} from '@/types'

import {
  emptyRoles,
  initiativePath,
  labelOf,
  useInitiativeMutation,
  useInitiatives,
  useMergeChecks,
} from './initiativeData'
import { InitiativePicker } from './parts'
import {
  blankStage,
  FACTS,
  holderOf,
  holderValue,
  OWNER_TEAM,
  removeStage,
  stageErrors,
} from './stageTable'

/** Show the stage of the link when the page opens. */
const scrollTo = (stage: HTMLElement | null) =>
  stage?.scrollIntoView({ block: 'center' })

type Options = { label: string; value: string }[]

const draftOf = ({
  guidance,
  record_only = false,
  stages = [],
}: Initiative) => ({
  guidance,
  record_only,
  stages,
})

/** Why GitHub does not wait for the approval in a repository. */
const PROBLEMS: Record<NonNullable<MergeCheck['problem']>, string> = {
  any_source:
    'the check imbi/approval has no source, so each token that can set commit statuses can pass it. Select the GitHub App of Imbi as its source.',
  no_permission:
    'the GitHub App of Imbi cannot set commit statuses. Give it Commit statuses: Read and write.',
  not_required:
    'the default branch does not require the check imbi/approval. Add it to a rule, with the GitHub App of Imbi as its source.',
  unsupported: 'its plugin cannot set a check on a pull request.',
}

/** The guidance and the stages of an initiative (ADR 0039). */
export function InitiativeProcess({
  initiative,
  linked,
  orgSlug,
}: {
  initiative: Initiative
  /** The stage in the URL. */
  linked?: string
  orgSlug: string
}) {
  const path = initiativePath(initiative.key, 'process')
  const canWrite = useHasPermission('initiative:process', orgSlug)
  // What the person started from: the server refuses the save when a
  // different person changed it since.
  const [saved, setSaved] = useState(() => draftOf(initiative))
  const [draft, setDraft] = useState(saved)
  const { guidance, record_only, stages } = draft
  const setStages = (next: InitiativeStage[]) =>
    setDraft({ ...draft, stages: next })
  const id = useId()
  const { data: all = [] } = useInitiatives(orgSlug)
  const { data: agentList = [] } = useAgentList(orgSlug)
  const { data: teamList = [] } = useTeams(orgSlug)
  const { data: environmentList = [] } = useEnvironments(orgSlug)
  const environments = environmentList.map((e) => ({
    label: e.name,
    value: e.slug,
  }))
  const agents = agentList.map((a) => ({ label: a.name, value: a.slug }))
  const workers = [
    ...agents.map((a) => ({
      label: `${a.label} (agent)`,
      value: `agent:${a.value}`,
    })),
    ...teamList.map((t) => ({
      label: `${t.name} (team)`,
      value: `team:${t.slug}`,
    })),
  ]
  const operations = buildDiffPatch(saved, draft)
  const save = useInitiativeMutation(orgSlug, (ops: PatchOperation[]) =>
    patchInitiative(orgSlug, initiative.key, ops).catch((error: unknown) => {
      // The message of a failed test has both tables.
      throw extractApiErrorDetail(error).startsWith('Patch test')
        ? new Error(
            'A different person changed this process. Load the page again.',
          )
        : error
    }),
  )
  useDirtyState(saved, draft, {
    // A link to a stage stays on this form.
    bypassPrefixes: ['/login', '/auth/', path],
    enabled: canWrite,
  })
  const disabled = !canWrite || save.isPending
  const errors = stageErrors(stages)
  const empty = emptyRoles({ roles: initiative.roles, stages })
  const { data: checks = [] } = useMergeChecks(orgSlug, initiative.key)
  const unchecked = checks.flatMap((c) =>
    c.problem ? [{ ...c, problem: c.problem }] : [],
  )
  const gone = saved.stages
    .map((s) => s.stage)
    .filter((name) => !stages.some((s) => s.stage === name))
  const copy = (key: string) => {
    const from = all.find((i) => i.key === key)
    if (from) setDraft(draftOf(from))
  }
  return (
    <form
      className="flex max-w-3xl flex-col gap-6"
      onSubmit={(e) => {
        e.preventDefault()
        save.mutate(
          [
            { op: 'test', path: '/guidance', value: saved.guidance },
            { op: 'test', path: '/stages', value: saved.stages },
            { op: 'test', path: '/record_only', value: saved.record_only },
            ...operations,
          ],
          {
            onSuccess: (next) => {
              setSaved(draftOf(next))
              setDraft(draftOf(next))
            },
          },
        )
      }}
    >
      {empty.length > 0 && (
        <Alert title="Nobody has these roles" variant="warning">
          {empty.join(', ')}. A decision waits until a person has its role.
          Other work goes to the owner of the ticket. Set the roles in Settings.
        </Alert>
      )}
      {unchecked.length > 0 && (
        <Alert title="GitHub can merge before the approval" variant="warning">
          <ul className="flex flex-col gap-1">
            {unchecked.map((c) => (
              <li key={c.project_id}>
                <Link
                  className="font-medium hover:underline"
                  to={projectPath({ id: c.project_id, slug: c.slug })}
                >
                  {c.name}
                </Link>
                : {PROBLEMS[c.problem]}
              </li>
            ))}
          </ul>
        </Alert>
      )}
      {canWrite && (
        <div className="flex items-center gap-2">
          <span className="text-secondary text-sm">Copy the process of</span>
          <InitiativePicker
            className="h-8 w-64"
            disabled={save.isPending}
            none={null}
            onChange={copy}
            orgSlug={orgSlug}
            value=""
          />
        </div>
      )}
      <Card className="flex flex-col gap-2 p-5">
        <label className="text-primary text-sm font-medium" htmlFor={id}>
          Guidance
        </label>
        <p className="text-tertiary text-[12.5px]">
          Agents read this in place of the base prompt of the organization when
          they work on a ticket of this initiative.
        </p>
        <Textarea
          disabled={disabled}
          id={id}
          onChange={(e) => setDraft({ ...draft, guidance: e.target.value })}
          rows={8}
          value={guidance}
        />
      </Card>
      <Card className="flex flex-col gap-4 p-5">
        <div>
          <h2 className="text-primary text-sm font-medium">Stages</h2>
          <p className="text-tertiary text-[12.5px]">
            A ticket goes through the stages in order. With no stages, Imbi does
            not move tickets.
          </p>
        </div>
        {stages.map((_, at) => (
          <StageFields
            agents={agents}
            at={at}
            disabled={disabled}
            environments={environments}
            error={errors[at]}
            key={at}
            linked={linked}
            onChange={(next) =>
              setStages(stages.map((s, i) => (i === at ? next : s)))
            }
            onMove={(by) => setStages(arraySwap(stages, at, at + by))}
            onRemove={() => setStages(removeStage(stages, at))}
            path={path}
            roles={initiative.roles ?? {}}
            stages={stages}
            workers={workers}
          />
        ))}
        {canWrite && (
          <Button
            className="self-start"
            disabled={disabled}
            onClick={() => setStages([...stages, blankStage()])}
            size="sm"
            type="button"
            variant="outline"
          >
            <Plus className="mr-1 size-4" />
            Add stage
          </Button>
        )}
        {(record_only || stages.some((s) => s.exit === 'fact')) && (
          <label className="text-primary flex items-start gap-2 text-sm">
            <Checkbox
              checked={record_only}
              className="mt-0.5"
              disabled={disabled}
              onCheckedChange={(v) =>
                setDraft({ ...draft, record_only: v === true })
              }
            />
            <span>
              Only record
              <span className="text-tertiary block text-[12.5px]">
                Imbi does not use these stages. The activity of each ticket
                shows where a fact would move it.
              </span>
            </span>
          </label>
        )}
      </Card>
      {canWrite && (
        <div className="flex items-center justify-end gap-3">
          <span
            className={`text-xs ${gone.length ? 'text-warning' : 'text-tertiary'}`}
          >
            {gone.length
              ? `Tickets in ${gone.map(labelOf).join(', ')} go to the stage before it when you save. A new name counts as a new stage.`
              : 'Tickets keep their stage when you save.'}
          </span>
          <Button
            disabled={
              !operations.length || errors.some(Boolean) || save.isPending
            }
            type="submit"
          >
            {save.isPending ? 'Saving…' : 'Save process'}
          </Button>
        </div>
      )}
    </form>
  )
}

/** Role names with commas between them, in order. */
function RoleInput({
  ariaLabel,
  listId,
  onChange,
  placeholder = 'product-owner',
  value,
}: {
  ariaLabel: string
  listId: string
  onChange: (roles: string[]) => void
  placeholder?: string
  value: string[]
}) {
  // The text while the person types; `null` shows the value.
  const [text, setText] = useState<null | string>(null)
  const parse = (v: string) => [
    ...new Set(v.split(',').map(normalizeLabel).filter(Boolean)),
  ]
  return (
    <Input
      aria-label={ariaLabel}
      className="h-9 w-56 font-mono text-[13px]"
      list={listId}
      onBlur={() => setText(null)}
      onChange={(e) => {
        setText(e.target.value)
        onChange(parse(e.target.value))
      }}
      placeholder={placeholder}
      value={text ?? value.join(', ')}
    />
  )
}

function Row({
  children,
  htmlFor,
  label,
}: {
  children: React.ReactNode
  htmlFor?: string
  label: string
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <label className="text-secondary w-32 text-[13px]" htmlFor={htmlFor}>
        {label}
      </label>
      {children}
    </div>
  )
}

function StageFields({
  agents,
  at,
  disabled,
  environments,
  error,
  linked,
  onChange,
  onMove,
  onRemove,
  path,
  roles,
  stages,
  workers,
}: {
  agents: Options
  /** The place of the stage in `stages`. */
  at: number
  disabled: boolean
  environments: Options
  error?: string
  linked?: string
  onChange: (stage: InitiativeStage) => void
  onMove: (by: -1 | 1) => void
  onRemove: () => void
  /** The URL of the tab. */
  path: string
  roles: Record<string, string>
  stages: InitiativeStage[]
  /** Who can do work: each agent and each team. */
  workers: Options
}) {
  const listId = useId()
  const stage = stages[at]
  const position = at + 1
  const name = stage.stage || `stage ${position}`
  const isLinked = !!linked && linked === stage.stage
  const decision = stage.exit === 'decision'
  const { agent = null, role = null } = stage.approver ?? {}
  return (
    <fieldset
      className={`flex flex-col gap-3 rounded-md border p-4 ${isLinked ? 'border-warning' : 'border-tertiary'}`}
      disabled={disabled}
      ref={isLinked ? scrollTo : undefined}
    >
      <legend className="sr-only">{labelOf(name)}</legend>
      <div className="flex items-center gap-2">
        <Link
          aria-label={`Link to ${name}`}
          className="text-tertiary w-5 font-mono text-xs hover:underline"
          to={`${path}/${encodeURIComponent(stage.stage)}`}
        >
          {position}
        </Link>
        <Input
          aria-invalid={!!error}
          aria-label={`Name of stage ${position}`}
          className="h-9 w-48 font-mono text-[13px]"
          onBlur={() => onChange({ ...stage, stage: slugify(stage.stage) })}
          onChange={(e) => onChange({ ...stage, stage: e.target.value })}
          placeholder="review"
          value={stage.stage}
        />
        <SegmentedControl
          ariaLabel={`When ${name} ends`}
          onValueChange={(exit) => {
            // A click on the same one must not remove who decides.
            if (exit === stage.exit) return
            onChange({
              ...blankStage(),
              exit: exit as InitiativeStage['exit'],
              fact: exit === 'fact' ? 'merged' : null,
              instructions: stage.instructions,
              stage: stage.stage,
            })
          }}
          value={stage.exit}
        >
          <SegmentedControlItem value="finished">Work</SegmentedControlItem>
          <SegmentedControlItem value="decision">Decision</SegmentedControlItem>
          <SegmentedControlItem value="fact">Fact</SegmentedControlItem>
        </SegmentedControl>
        {!disabled && (
          <div className="ml-auto flex">
            <Button
              aria-label={`Move ${name} up`}
              disabled={at === 0}
              onClick={() => onMove(-1)}
              size="icon"
              type="button"
              variant="ghost"
            >
              <ArrowUp className="size-4" />
            </Button>
            <Button
              aria-label={`Move ${name} down`}
              disabled={position === stages.length}
              onClick={() => onMove(1)}
              size="icon"
              type="button"
              variant="ghost"
            >
              <ArrowDown className="size-4" />
            </Button>
            <Button
              aria-label={`Remove ${name}`}
              onClick={onRemove}
              size="icon"
              type="button"
              variant="ghost"
            >
              <X className="size-4" />
            </Button>
          </div>
        )}
      </div>
      <datalist id={listId}>
        {Object.keys(roles).map((r) => (
          <option key={r} value={r} />
        ))}
      </datalist>
      {stage.fact && (
        <Row label="Wait until">
          <Combobox
            className="h-9 w-80"
            disabled={disabled}
            onChange={(v) =>
              onChange({
                ...stage,
                environment: null,
                fact: v as InitiativeStage['fact'],
                on_failed_check: 'hold',
                promote: false,
                review_agent: null,
              })
            }
            options={Object.entries(FACTS).map(([value, label]) => ({
              label,
              value,
            }))}
            value={stage.fact}
          />
          {stage.fact === 'deployed' && (
            <Combobox
              className="h-9 w-48"
              disabled={disabled}
              onChange={(v) => onChange({ ...stage, environment: v || null })}
              options={environments}
              value={stage.environment ?? ''}
            />
          )}
        </Row>
      )}
      {(stage.fact === 'deployed' || stage.fact === 'released') && (
        <Row label="">
          <label className="text-primary flex items-start gap-2 text-sm">
            <Checkbox
              checked={stage.promote ?? false}
              className="mt-0.5"
              disabled={disabled}
              onCheckedChange={(v) =>
                onChange({
                  ...stage,
                  on_failed_check: 'hold',
                  promote: v === true,
                  review_agent: null,
                })
              }
            />
            <span>
              {stage.fact === 'deployed' ? 'Imbi promotes' : 'Imbi releases'}
              <span className="text-tertiary block text-[12.5px]">
                {stage.fact === 'deployed'
                  ? 'From the environment of the deploy stage before this one, when the checks of the organization pass.'
                  : 'Imbi cuts a release at the merge commit of each project that releases and does not deploy.'}
              </span>
            </span>
          </label>
        </Row>
      )}
      {stage.promote && (
        <Row htmlFor={`stage-${at}-review-agent`} label="Reviewed by agent">
          <Combobox
            className="h-9 w-64"
            disabled={disabled}
            id={`stage-${at}-review-agent`}
            onChange={(v) => onChange({ ...stage, review_agent: v || null })}
            options={[{ label: 'No review', value: '' }, ...agents]}
            value={stage.review_agent ?? ''}
          />
        </Row>
      )}
      {stage.promote && stage.fact === 'deployed' && (
        <Row htmlFor={`stage-${at}-on-failed-check`} label="When a check fails">
          <Combobox
            className="h-9 w-64"
            disabled={disabled}
            id={`stage-${at}-on-failed-check`}
            onChange={(v) =>
              onChange({
                ...stage,
                on_failed_check: v as InitiativeStage['on_failed_check'],
              })
            }
            options={[
              { label: 'Hold the next promotion', value: 'hold' },
              { label: 'Roll back the deploy', value: 'rollback' },
            ]}
            value={stage.on_failed_check ?? 'hold'}
          />
        </Row>
      )}
      {decision ? (
        <>
          <Row label="Decided by agent">
            <Combobox
              className="h-9 w-64"
              disabled={disabled}
              onChange={(v) =>
                onChange({ ...stage, approver: { agent: v || null, role } })
              }
              options={[{ label: 'No agent', value: '' }, ...agents]}
              value={agent ?? ''}
            />
          </Row>
          <Row label={agent ? 'Or by role' : 'Decided by role'}>
            <RoleInput
              ariaLabel={`Role that decides ${name}`}
              listId={listId}
              onChange={([next]) =>
                onChange({ ...stage, approver: { agent, role: next ?? null } })
              }
              value={role ? [role] : []}
            />
          </Row>
          {!agent && !role && (
            <p className="text-tertiary text-xs">
              Nobody decides: a ticket goes past this stage.
            </p>
          )}
          <Row label="After a no">
            <Combobox
              className="h-9 w-64"
              disabled={disabled}
              onChange={(v) => onChange({ ...stage, on_no: v || null })}
              options={[
                { label: 'Close the ticket', value: '' },
                ...stages
                  .slice(0, at)
                  .map((s) => s.stage)
                  .filter(Boolean)
                  .map((s) => ({ label: `Back to ${labelOf(s)}`, value: s })),
              ]}
              value={stage.on_no ?? ''}
            />
          </Row>
        </>
      ) : (
        <Row label="Done by">
          <Combobox
            className="h-9 w-64"
            disabled={disabled}
            onChange={(v) => onChange({ ...stage, holder: holderOf(v) })}
            options={[
              { label: 'A role', value: '' },
              { label: 'The team that owns the project', value: OWNER_TEAM },
              ...workers,
            ]}
            value={holderValue(stage)}
          />
          {!holderValue(stage) && (
            <RoleInput
              ariaLabel={`Roles that do ${name}`}
              listId={listId}
              onChange={(roles) =>
                onChange({ ...stage, holder: { ...holderOf(''), roles } })
              }
              placeholder="developer, lead"
              value={stage.holder?.roles ?? []}
            />
          )}
          {stage.fact &&
            !holderValue(stage) &&
            !stage.holder?.roles?.length && (
              <p className="text-tertiary text-xs">
                The owner has the ticket while it waits.
              </p>
            )}
        </Row>
      )}
      <Textarea
        aria-label={`Instructions for ${name}`}
        onChange={(e) => onChange({ ...stage, instructions: e.target.value })}
        placeholder={
          decision ? 'How to decide (optional)' : 'What to do (optional)'
        }
        rows={2}
        value={stage.instructions}
      />
      {error && (
        <p className="text-danger text-xs" role="alert">
          {error}
        </p>
      )}
    </fieldset>
  )
}
