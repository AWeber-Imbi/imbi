import { useMemo, useState } from 'react'

import { ArrowDown, ArrowUp, Copy, Plus, Trash2 } from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import type { JsonSchema } from '@/components/workflows/types'
import { cn } from '@/lib/utils'

import { ConditionList } from './ConditionList'
import {
  type Action,
  ACTION_TYPES,
  actionBadges,
  actionModels,
  actionSummary,
  type ActionType,
  moveAction,
  newAction,
  replaceAction,
  type Stage,
  stageOf,
  STAGES,
  withStage,
} from './editorModel'
import { ErrorList, Part, SELECT } from './parts'
import { SchemaForm } from './SchemaForm'

/** The fields of a claude action that name a file of the swarm. */
const PROMPTS = [
  ['task_prompt', 'Task prompt'],
  ['planning_prompt', 'Planning prompt'],
  ['validation_prompt', 'Validation prompt'],
] as const

/**
 * The actions in three groups (Primary, Followup, On error), and the
 * detail of the selected one (design 2).
 */
export function ActionsSection({
  actions,
  errors,
  files,
  onChange,
  orgSlug,
  readOnly = false,
  schema,
}: {
  actions: Action[]
  errors: Map<number, string[]>
  /** The paths of the files of the swarm. */
  files: string[]
  /** `shifted` is true when an action moved to a different index. */
  onChange: (actions: Action[], shifted?: boolean) => void
  orgSlug: string
  /** Actions can be selected and read, not changed. */
  readOnly?: boolean
  schema: JsonSchema
}) {
  const [selected, setSelected] = useState<null | number>(null)
  const action = selected === null ? undefined : actions[selected]
  const update = (next: Action) => {
    if (selected !== null) onChange(replaceAction(actions, selected, next))
  }
  const models = useMemo(() => actionModels(schema), [schema])
  const add = (type: ActionType) => {
    onChange([...actions, newAction(type, actions)])
    setSelected(actions.length)
  }

  return (
    <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-6 max-lg:grid-cols-1">
      <div className="flex flex-col gap-4">
        {STAGES.map((stage) => {
          const rows = actions
            .map((a, index) => ({ a, index }))
            .filter(({ a }) => stageOf(a) === stage.id)
          if (!rows.length && stage.id !== 'primary') return null
          return (
            <div className="flex flex-col gap-1.5" key={stage.id}>
              <h3 className="text-tertiary text-xs">{stage.label}</h3>
              {rows.map(({ a, index }, n) => {
                const badges = actionBadges(a)
                return (
                  <button
                    aria-pressed={selected === index}
                    className={cn(
                      'flex flex-col gap-1 rounded-md border border-tertiary p-2 text-left',
                      selected === index && 'border-amber-border',
                      errors.has(index) && 'border-danger',
                    )}
                    key={index}
                    onClick={() => setSelected(index)}
                    type="button"
                  >
                    <span className="flex items-center gap-2 text-sm">
                      <span className="text-tertiary font-mono text-xs">
                        {n + 1}
                      </span>
                      <Badge variant="neutral">{a.type}</Badge>
                      <span className="font-medium">{a.name}</span>
                    </span>
                    <span className="text-secondary truncate font-mono text-xs">
                      {actionSummary(a)}
                    </span>
                    {badges.length > 0 && (
                      <span className="flex flex-wrap gap-1">
                        {badges.map((b) => (
                          <Badge key={b} variant="outline">
                            {b}
                          </Badge>
                        ))}
                      </span>
                    )}
                  </button>
                )
              })}
            </div>
          )
        })}
        <DropdownMenu>
          <DropdownMenuTrigger asChild disabled={readOnly}>
            <Button className="self-start" size="sm" variant="outline">
              <Plus /> Add action
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start">
            {ACTION_TYPES.map((t) => (
              <DropdownMenuItem key={t.type} onSelect={() => add(t.type)}>
                <span className="font-mono">{t.type}</span>
                <span className="text-tertiary ml-2 text-xs">{t.note}</span>
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      {action && selected !== null ? (
        <fieldset className="min-w-0" disabled={readOnly}>
          <ActionDetail
            action={action}
            common={models.common}
            errors={errors.get(selected) ?? []}
            files={files}
            handlers={actions
              .filter((a) => stageOf(a) === 'on_error')
              .map((a) => a.name)}
            key={selected}
            model={models.model[action.type]}
            onChange={update}
            onDelete={() => {
              onChange(replaceAction(actions, selected), true)
              setSelected(null)
            }}
            onDuplicate={() => {
              const copy = {
                ...action,
                name: newAction(action.type, actions).name,
              }
              onChange([...actions, copy])
              setSelected(actions.length)
            }}
            onMove={(step) => {
              const next = moveAction(actions, selected, step)
              if (next === actions) return
              onChange(next, true)
              setSelected(next.indexOf(action))
            }}
            orgSlug={orgSlug}
            schema={schema}
          />
        </fieldset>
      ) : (
        <p className="text-tertiary text-sm">Select an action to edit it.</p>
      )}
    </div>
  )
}

function ActionDetail({
  action,
  common,
  errors,
  files,
  handlers,
  model,
  onChange,
  onDelete,
  onDuplicate,
  onMove,
  orgSlug,
  schema,
}: {
  action: Action
  common: string[]
  errors: string[]
  files: string[]
  handlers: string[]
  model: string
  onChange: (action: Action) => void
  onDelete: () => void
  onDuplicate: () => void
  onMove: (step: -1 | 1) => void
  orgSlug: string
  schema: JsonSchema
}) {
  const onError = stageOf(action) === 'on_error'
  // A claude action selects each prompt from the files of the swarm.
  const prompts = action.type === 'claude' ? PROMPTS : []
  const id = `action-${action.name}`
  const set = (patch: Record<string, unknown>) =>
    onChange({ ...action, ...patch } as Action)
  const form = (props: {
    json?: string[]
    omit?: string[]
    pick?: string[]
  }) => (
    <SchemaForm
      idPrefix={id}
      model={model}
      onChange={(v) => onChange(v as Action)}
      orgSlug={orgSlug}
      schema={schema}
      value={action}
      {...props}
    />
  )

  return (
    <div className="border-tertiary flex flex-col gap-4 rounded-lg border p-4">
      <div className="flex items-center gap-1">
        <Badge variant="neutral">{action.type}</Badge>
        <span className="flex-1" />
        {(
          [
            ['Move up', ArrowUp, () => onMove(-1)],
            ['Move down', ArrowDown, () => onMove(1)],
            ['Duplicate', Copy, onDuplicate],
            ['Delete', Trash2, onDelete],
          ] as const
        ).map(([label, Icon, onClick]) => (
          <Button
            aria-label={label}
            key={label}
            onClick={onClick}
            size="icon"
            variant="ghost"
          >
            <Icon />
          </Button>
        ))}
      </div>
      <ErrorList errors={errors} />
      <div className="grid grid-cols-2 gap-3">
        <FormField htmlFor={`${id}-name`} label="Name" required>
          <Input
            id={`${id}-name`}
            onChange={(e) => set({ name: e.target.value })}
            value={action.name}
          />
        </FormField>
        <FormField htmlFor={`${id}-stage`} label="Stage">
          <select
            className={SELECT}
            id={`${id}-stage`}
            onChange={(e) =>
              onChange(withStage(action, e.target.value as Stage))
            }
            value={stageOf(action)}
          >
            {STAGES.map((s) => (
              <option key={s.id} value={s.id}>
                {s.label}
              </option>
            ))}
          </select>
        </FormField>
      </div>

      <Part title={`${action.type} fields`}>
        {form({ omit: [...common, ...prompts.map(([f]) => f)] })}
        {prompts.map(([field, label]) => {
          const value = String(action[field] ?? '')
          return (
            <FormField
              description="The path of a file of the swarm (Files)"
              htmlFor={`${id}-${field}`}
              key={field}
              label={label}
              required={field === 'task_prompt'}
            >
              <select
                aria-required={field === 'task_prompt'}
                className={SELECT}
                id={`${id}-${field}`}
                onChange={(e) => set({ [field]: e.target.value || null })}
                value={value}
              >
                <option value="">None</option>
                {/* Keep a value that names no file, so it shows. */}
                {[...new Set([value, ...files])].filter(Boolean).map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </select>
            </FormField>
          )
        })}
      </Part>

      <Part title="When it runs">
        <ConditionList
          conditions={
            Array.isArray(action.conditions)
              ? (action.conditions as Record<string, unknown>[])
              : []
          }
          conditionType={String(action.condition_type ?? 'all')}
          id={`${id}-conditions`}
          onChange={set}
        />
        {form({ json: ['filter'], pick: ['filter'] })}
      </Part>

      {onError ? (
        <Part title="Handler">
          {form({
            json: ['error_filter'],
            pick: ['recovery_behavior', 'max_retry_attempts', 'error_filter'],
          })}
        </Part>
      ) : (
        <>
          <Part title="Commit">
            {form({
              pick: ['committable', 'commit_message', 'ai_commit', 'trailers'],
            })}
          </Part>
          <Part title="Errors and time">
            {form({ pick: ['ignore_errors', 'timeout'] })}
            <FormField htmlFor={`${id}-handler`} label="Error handler">
              <select
                className={SELECT}
                id={`${id}-handler`}
                onChange={(e) => set({ on_error: e.target.value || null })}
                value={String(action.on_error ?? '')}
              >
                <option value="">None</option>
                {handlers.map((h) => (
                  <option key={h}>{h}</option>
                ))}
              </select>
            </FormField>
          </Part>
        </>
      )}
    </div>
  )
}
