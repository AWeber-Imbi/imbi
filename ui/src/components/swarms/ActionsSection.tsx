import { useState } from 'react'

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
  actionSummary,
  COMMON_KEYS,
  moveAction,
  newAction,
  stageOf,
  STAGES,
} from './editorModel'
import { SchemaForm } from './SchemaForm'

/** The `$defs` model of each action type. */
const MODEL: Record<string, string> = {
  callable: 'WorkflowCallableAction',
  claude: 'WorkflowClaudeAction',
  docker: 'WorkflowDockerAction',
  file: 'WorkflowFileAction',
  git: 'WorkflowGitAction',
  github: 'WorkflowGitHubAction',
  imbi: 'WorkflowImbiAction',
  jira: 'WorkflowJiraAction',
  shell: 'WorkflowShellAction',
  template: 'WorkflowTemplateAction',
}

const SELECT =
  'border-input bg-background h-9 w-full rounded-md border px-2 text-sm'

/**
 * The actions in three groups (Primary, Followup, On error), and the
 * detail of the selected one (design 2).
 */
export function ActionsSection({
  actions,
  errors,
  onChange,
  orgSlug,
  schema,
}: {
  actions: Action[]
  errors: Map<number, string[]>
  onChange: (actions: Action[]) => void
  orgSlug: string
  schema: JsonSchema
}) {
  const [selected, setSelected] = useState<null | number>(null)
  const action = selected === null ? undefined : actions[selected]
  const update = (next: Action) =>
    onChange(actions.map((a, i) => (i === selected ? next : a)))
  const add = (type: (typeof ACTION_TYPES)[number]['type']) => {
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
              {rows.map(({ a, index }, n) => (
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
                  {actionBadges(a).length > 0 && (
                    <span className="flex flex-wrap gap-1">
                      {actionBadges(a).map((b) => (
                        <Badge key={b} variant="outline">
                          {b}
                        </Badge>
                      ))}
                    </span>
                  )}
                </button>
              ))}
            </div>
          )
        })}
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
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
        <ActionDetail
          action={action}
          errors={errors.get(selected) ?? []}
          handlers={actions
            .filter((a) => stageOf(a) === 'on_error')
            .map((a) => a.name)}
          key={selected}
          onChange={update}
          onDelete={() => {
            onChange(actions.filter((_, i) => i !== selected))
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
            onChange(next)
            setSelected(next.indexOf(action))
          }}
          orgSlug={orgSlug}
          schema={schema}
        />
      ) : (
        <p className="text-tertiary text-sm">Select an action to edit it.</p>
      )}
    </div>
  )
}

function ActionDetail({
  action,
  errors,
  handlers,
  onChange,
  onDelete,
  onDuplicate,
  onMove,
  orgSlug,
  schema,
}: {
  action: Action
  errors: string[]
  handlers: string[]
  onChange: (action: Action) => void
  onDelete: () => void
  onDuplicate: () => void
  onMove: (step: -1 | 1) => void
  orgSlug: string
  schema: JsonSchema
}) {
  const model = MODEL[action.type]
  const onError = stageOf(action) === 'on_error'
  const id = `action-${action.name}`
  const set = (patch: Record<string, unknown>) =>
    onChange({ ...action, ...patch } as Action)
  const form = (props: { json?: string[]; pick: string[] }) => (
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
        <Button
          aria-label="Move up"
          onClick={() => onMove(-1)}
          size="icon"
          variant="ghost"
        >
          <ArrowUp />
        </Button>
        <Button
          aria-label="Move down"
          onClick={() => onMove(1)}
          size="icon"
          variant="ghost"
        >
          <ArrowDown />
        </Button>
        <Button
          aria-label="Duplicate"
          onClick={onDuplicate}
          size="icon"
          variant="ghost"
        >
          <Copy />
        </Button>
        <Button
          aria-label="Delete"
          onClick={onDelete}
          size="icon"
          variant="ghost"
        >
          <Trash2 />
        </Button>
      </div>
      {errors.length > 0 && (
        <ul className="text-danger text-sm">
          {errors.map((e) => (
            <li key={e}>{e}</li>
          ))}
        </ul>
      )}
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
            onChange={(e) => set({ stage: e.target.value })}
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
        <SchemaForm
          idPrefix={id}
          model={model}
          omit={COMMON_KEYS}
          onChange={(v) => onChange(v as Action)}
          orgSlug={orgSlug}
          schema={schema}
          value={action}
        />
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
          onChange={(conditions, conditionType) =>
            set({ condition_type: conditionType, conditions })
          }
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

function Part({
  children,
  title,
}: {
  children: React.ReactNode
  title: string
}) {
  return (
    <section className="flex flex-col gap-3">
      <h3 className="text-sm font-medium">{title}</h3>
      {children}
    </section>
  )
}
