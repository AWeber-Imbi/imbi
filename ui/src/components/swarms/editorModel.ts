import type { JsonSchema } from '@/components/workflows/types'

// The editor state of a swarm and the pure helpers of the editor
// (design 2). The definition is the parsed workflow.toml, as JSON.

export type Action = Record<string, unknown> & {
  name: string
  stage?: Stage
  type: ActionType
}

export type ActionType = (typeof ACTION_TYPES)[number]['type']

export type Definition = Record<string, unknown> & { actions?: Action[] }

export interface Draft {
  agent: string
  definition: Definition
  description: string
  files: Record<string, string>
  name: string
  owner_team: string
  slack_channel: string
  slack_notify: boolean
  /** Only for a new swarm; the slug does not change after the first save. */
  slug: string
}

export type Section =
  | 'actions'
  | 'conditions'
  | 'files'
  | 'filter'
  | 'plugins'
  | 'repository'
  | 'settings'

export type Stage = 'followup' | 'on_error' | 'primary'

export const SECTIONS: { id: Section; label: string }[] = [
  { id: 'settings', label: 'Settings' },
  { id: 'repository', label: 'Repository' },
  { id: 'filter', label: 'Filter' },
  { id: 'conditions', label: 'Conditions' },
  { id: 'actions', label: 'Actions' },
  { id: 'files', label: 'Files' },
  { id: 'plugins', label: 'Plugins' },
]

export const STAGES: { id: Stage; label: string }[] = [
  { id: 'primary', label: 'Primary' },
  { id: 'followup', label: 'Followup' },
  { id: 'on_error', label: 'On error' },
]

/** The ten action types, with the line that the "Add action" menu shows. */
export const ACTION_TYPES = [
  { note: 'Run a Python function on the runner', type: 'callable' },
  { note: 'Ask Claude to change the repository', type: 'claude' },
  { note: 'Extract files from an image', type: 'docker' },
  { note: 'Write, copy, move, or delete files', type: 'file' },
  { note: 'Extract from history or clone a repository', type: 'git' },
  { note: 'Change repository settings', type: 'github' },
  { note: 'Read or write Imbi', type: 'imbi' },
  { note: 'Create a Jira ticket', type: 'jira' },
  { note: 'Run a shell command', type: 'shell' },
  { note: 'Render a template into the repository', type: 'template' },
] as const

/**
 * The `$defs` model of each action type, from the discriminator of
 * `actions`, and the keys that all action models share. The other keys
 * of a model are the fields of its type.
 */
export function actionModels(schema: JsonSchema): {
  common: string[]
  model: Record<string, string>
} {
  const items = schema.properties?.actions?.items as
    | undefined
    | { discriminator?: { mapping?: Record<string, string> } }
  const model = Object.fromEntries(
    Object.entries(items?.discriminator?.mapping ?? {}).map(([type, ref]) => [
      type,
      ref.replace('#/$defs/', ''),
    ]),
  )
  const keys = Object.values(model).map((m) =>
    Object.keys(schema.$defs?.[m]?.properties ?? {}),
  )
  const common = keys.length
    ? keys[0].filter((k) => keys.every((ks) => ks.includes(k)))
    : []
  return { common, model }
}

/** The section of each top-level key of the definition. */
const SECTION_OF: Record<string, Section> = {
  actions: 'actions',
  condition_type: 'conditions',
  conditions: 'conditions',
  filter: 'filter',
  git: 'repository',
  github: 'repository',
  max_followup_cycles: 'repository',
  plugins: 'plugins',
  use_devcontainers: 'repository',
}

/** The badges of an action row. */
export function actionBadges(action: Action): string[] {
  const conditions = Array.isArray(action.conditions)
    ? action.conditions.length
    : 0
  return [
    conditions
      ? `${conditions} ${conditions === 1 ? 'condition' : 'conditions'}`
      : '',
    action.filter ? 'filter' : '',
    action.committable === false ? 'no commit' : '',
    action.ignore_errors === true ? 'ignore errors' : '',
    typeof action.timeout === 'string' && action.timeout !== '1h'
      ? `timeout ${action.timeout}`
      : '',
    typeof action.on_error === 'string' && action.on_error
      ? `handler: ${action.on_error}`
      : '',
  ].filter(Boolean)
}

/** One line about an action for its row. */
export function actionSummary(action: Action): string {
  const text = (key: string) =>
    typeof action[key] === 'string' ? (action[key] as string) : ''
  const first = (value: string) => value.split('\n')[0].slice(0, 80)
  switch (action.type) {
    case 'callable':
      return first(text('callable'))
    case 'claude':
      return first(`claude: ${text('task_prompt')}`)
    case 'file':
      return first(`${text('command')} ${text('path') || text('pattern')}`)
    case 'shell':
      return first(text('command'))
    case 'template':
      return first(`${text('source')} → ${text('destination')}`)
    default:
      return first(text('command'))
  }
}

/**
 * The validation errors of the API (`loc: message`) by section, and the
 * errors of each action by its index.
 */
export function errorsByPlace(errors: string[]): {
  actions: Map<number, string[]>
  sections: Map<Section, string[]>
} {
  const actions = new Map<number, string[]>()
  const sections = new Map<Section, string[]>()
  for (const error of errors) {
    const [loc] = error.split(':', 1)
    const [key, index] = loc.split('.')
    const section = SECTION_OF[key] ?? 'settings'
    sections.set(section, [...(sections.get(section) ?? []), error])
    if (section === 'actions' && /^\d+$/.test(index ?? '')) {
      const n = Number(index)
      actions.set(n, [...(actions.get(n) ?? []), error])
    }
  }
  return { actions, sections }
}

/**
 * Move the action at `index` one place up or down among the actions of
 * its stage. The list keeps the order of the other stages.
 */
export function moveAction(
  actions: Action[],
  index: number,
  step: -1 | 1,
): Action[] {
  const stage = stageOf(actions[index])
  let other = index + step
  while (
    other >= 0 &&
    other < actions.length &&
    stageOf(actions[other]) !== stage
  )
    other += step
  if (other < 0 || other >= actions.length) return actions
  const next = [...actions]
  ;[next[index], next[other]] = [next[other], next[index]]
  return next
}

/** A new action of `type`, with a name that no other action has. */
export function newAction(type: ActionType, actions: Action[]): Action {
  const names = new Set(actions.map((a) => a.name))
  let n = 1
  while (names.has(`${type}-${n}`)) n += 1
  return { name: `${type}-${n}`, stage: 'primary', type }
}

/**
 * Replace the action at `index` with `next`, or remove it when `next` is
 * undefined. The `on_error` references to the old action follow a rename;
 * they clear when the action is removed or is no longer an error handler.
 */
export function replaceAction(
  actions: Action[],
  index: number,
  next?: Action,
): Action[] {
  const old = actions[index].name
  const handler = next && stageOf(next) === 'on_error' ? next.name : null
  return actions.flatMap((a, i) => {
    if (i === index) return next ? [next] : []
    return a.on_error === old ? [{ ...a, on_error: handler }] : [a]
  })
}

export function stageOf(action: Action): Stage {
  return action.stage ?? 'primary'
}

/**
 * Move `action` to `stage` and remove the fields that the new stage does
 * not accept: an error handler has no commit (message or trailers),
 * `on_error`, or `ignore_errors`; the other stages have no recovery settings.
 */
export function withStage(action: Action, stage: Stage): Action {
  const next: Action = { ...action, stage }
  if (stage === 'on_error') {
    next.committable = false
    // The API rejects these when `committable` is false.
    delete next.commit_message
    delete next.trailers
    delete next.ignore_errors
    delete next.on_error
  } else {
    delete next.error_filter
    delete next.max_retry_attempts
    delete next.recovery_behavior
    // The handler had `committable: false`; a primary action commits.
    if (stageOf(action) === 'on_error') delete next.committable
  }
  return next
}
