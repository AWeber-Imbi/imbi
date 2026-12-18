import { slugify } from '@/lib/utils'
import type {
  Agent,
  AgentPlugin,
  AgentSettings,
  AgentSubagent,
  AgentToolConfig,
  ClaudeSettings,
  ClaudeSettingsPath,
  PromptParams,
  PromptVariable,
  PromptVersion,
  PromptVersionCreate,
} from '@/types'

// The editor state of one agent, and the conversions between that state,
// the agent API, and the prompt CMS. The model and its parameters are
// stored only in the prompt CMS; the agent keeps a `prompt_ref`.

export interface AgentDraft {
  icon: string
  name: string
  prompt: PromptDraft
  settings: SettingsDraft
  slackChannel: string
  slug: string
  /** The agents that this agent can delegate to, in order. */
  subagents: AgentSubagent[]
  tags: AgentTag[]
  team: string
  /** The enabled tools, by tool key. A tool that is not here is off. */
  tools: AgentTools
}

export type AgentTag = Agent['tags'][number]

export type AgentTools = Record<string, AgentToolConfig>

/**
 * The agent platform settings (ADR 0022) that the editor does not
 * show. A save keeps them as they are.
 */
export type KeptSettings = Partial<
  Pick<
    AgentSettings,
    'approval_tools' | 'denied_tools' | 'permission_mode' | 'sandbox'
  >
>

export type ParamKey = 'maxTokens' | 'promptCaching'

export interface ParamState {
  on: boolean
  value: string
}

export const EFFORT_LEVELS = ['low', 'medium', 'high', 'xhigh', 'max'] as const

export type Effort = (typeof EFFORT_LEVELS)[number]

export const DEFAULT_EFFORT: Effort = 'medium'

export interface PromptDraft {
  /** Set for a Claude model, null for any other model. */
  effort: Effort | null
  model: null | string
  params: Record<ParamKey, ParamState>
  system: string
}

export interface SettingsDraft {
  /** Claude Code settings, as JSON text. Empty is none. */
  claudeSettings: string
  /** The slugs of the egress destinations that the agent's pods reach. */
  egressDestinations: string[]
  /** The `secret://` reference of the agent's GitHub App binding. */
  githubAppBinding: string
  kept: KeptSettings
  maxConcurrentTasks: string
  /** Agent memory (ADR 0036). Folders are one on each line. */
  memory: { enabled: boolean; read: string; write: string }
  /** The `secret://` reference of the agent's model key. Empty is the
   * organization's key. */
  monthlyCostCap: string
  /** Plugins from the allowed marketplaces. The API pins each one. */
  plugins: AgentPlugin[]
  /** Runner labels, separated by commas. */
  requiredLabels: string
  /** A duration such as `4h` or `1d`. Empty is no SLA. */
  responseSla: string
  /** `secret://` references, one on each line. */
  secrets: string
  taskBudget: string
  taskTimeout: string
}

// The Claude Code settings paths (an allowlist). `satisfies` fails the
// build when the API adds a path that is not here.
export const SETTINGS_PATHS = Object.keys({
  attribution: true,
  cleanupPeriodDays: true,
  hooks: true,
  includeCoAuthoredBy: true,
  'permissions.allow': true,
  'permissions.ask': true,
  'permissions.deny': true,
  respectGitignore: true,
} satisfies Record<ClaudeSettingsPath, true>) as ClaudeSettingsPath[]

// JSON keys, not the dotted SETTINGS_PATHS: `permissions.allow` is the
// `allow` key of a `permissions` object.
export const SETTINGS_HELP =
  'Claude Code settings, as JSON. Allowed keys: attribution, ' +
  'cleanupPeriodDays, hooks, includeCoAuthoredBy, permissions (allow, ask, ' +
  'deny), respectGitignore. Example: ' +
  '{"permissions": {"allow": ["Bash(make *)"]}}. ' +
  'An allow rule cannot give a tool outside the tool map.'

export const AGENT_PROMPT_NAMESPACE = 'agents'
export const AGENT_PROMPT_LABEL = 'stable'

// The prompt version `params` key for each editor control. `max_tokens`
// is a PromptParams field. The others are pass-through keys: PromptParams
// accepts extra keys.
export const PARAM_FIELDS: Record<ParamKey, string> = {
  maxTokens: 'max_tokens',
  promptCaching: 'prompt_cache_ttl',
}

const EFFORT_FIELD = 'effort'

// Keys that earlier versions of the editor wrote. The agent runtime
// cannot send them, so a save removes them.
const RETIRED_FIELDS = ['temperature', 'thinking_budget', 'top_k', 'top_p']

const INTEGER_PARAMS = new Set<ParamKey>(['maxTokens'])

// The value a control shows when it is first switched on.
const PARAM_DEFAULTS: Record<ParamKey, string> = {
  maxTokens: '8192',
  promptCaching: '5m',
}

export function agentPromptRef(namespace: string, slug: string): string {
  return `${namespace}/${slug}@${AGENT_PROMPT_LABEL}`
}

/** Return a field-name to message map. An empty map means valid. */
export function draftErrors(draft: AgentDraft): Record<string, string> {
  const errors: Record<string, string> = {}
  if (!draft.name.trim()) errors.name = 'Agent name is required'
  if (!draft.slug) errors.name = errors.name ?? 'Name must contain a letter'
  if (!draft.team) errors.team = 'Owner team is required'
  const s = draft.settings
  if (parseSettingsText(s.claudeSettings) === null)
    errors.claudeSettings = 'Enter a JSON object'
  if (s.monthlyCostCap.trim() && parseMoney(s.monthlyCostCap) === null)
    errors.monthlyCostCap = 'Enter an amount, for example $400'
  if (s.taskBudget.trim() && parseMoney(s.taskBudget) === null)
    errors.taskBudget = 'Enter an amount, for example $5'
  if (s.maxConcurrentTasks.trim() && !/^[1-9]\d*$/.test(s.maxConcurrentTasks))
    errors.maxConcurrentTasks = 'Enter a whole number above 0'
  if (s.taskTimeout.trim() && parseDuration(s.taskTimeout) === null)
    errors.taskTimeout = 'Enter a duration, for example 30m or 2h'
  const sla = s.responseSla.trim()
  if (sla && !(RESPONSE_SLA.test(sla) && /[1-9]/.test(sla)))
    errors.responseSla = 'Enter a duration, for example 4h, 1d or 1h30m'
  if (parseLabels(s.requiredLabels).some((l) => !RUNNER_LABEL.test(l)))
    errors.requiredLabels =
      'Use lower-case letters, digits, ".", "_", and "-", for example gpu'
  if (s.githubAppBinding.trim() && !BINDING_REF.test(s.githubAppBinding.trim()))
    errors.githubAppBinding = 'Use secret://<scope>/<path>'
  for (const key of Object.keys(PARAM_FIELDS) as ParamKey[]) {
    const p = draft.prompt.params[key]
    if (!p.on) continue
    if (INTEGER_PARAMS.has(key) && !/^[1-9]\d*$/.test(p.value))
      errors[`param.${key}`] = 'Enter a whole number above 0'
  }
  return errors
}

export function draftFromAgent(
  agent: Agent,
  prompt: null | PromptVersion,
): AgentDraft {
  const settings: Partial<AgentSettings> = agent.settings ?? {}
  return {
    icon: agent.icon ?? '',
    name: agent.name,
    prompt: promptDraftFromVersion(prompt),
    settings: {
      claudeSettings: settingsText(settings.claude_settings),
      egressDestinations: settings.egress_destinations ?? [],
      githubAppBinding: settings.github_app_binding ?? '',
      kept: {
        approval_tools: settings.approval_tools,
        denied_tools: settings.denied_tools,
        permission_mode: settings.permission_mode,
        sandbox: settings.sandbox,
      },
      maxConcurrentTasks:
        settings.max_concurrent_tasks == null
          ? ''
          : String(settings.max_concurrent_tasks),
      memory: {
        enabled: settings.memory?.enabled ?? false,
        read: (settings.memory?.read ?? []).join('\n'),
        write: (settings.memory?.write ?? []).join('\n'),
      },
      monthlyCostCap:
        settings.monthly_cost_cap == null
          ? ''
          : formatMoney(settings.monthly_cost_cap),
      plugins: settings.plugins ?? [],
      requiredLabels: (settings.required_labels ?? []).join(', '),
      responseSla: settings.response_sla ?? '',
      secrets: (settings.secrets ?? []).join('\n'),
      taskBudget:
        settings.task_budget == null
          ? ''
          : formatMoney(settings.task_budget, 6),
      taskTimeout:
        settings.task_timeout_seconds == null
          ? ''
          : formatDuration(settings.task_timeout_seconds),
    },
    slackChannel: agent.slack_channel ?? '',
    slug: agent.slug,
    subagents: (agent.subagents ?? []).map((s) => ({
      agent_id: s.agent_id,
      instructions: s.instructions ?? '',
    })),
    tags: agent.tags,
    team: agent.team?.slug ?? '',
    tools: agent.tools ?? {},
  }
}

/** A new-agent draft that copies `source`, named "<name> copy". */
export function duplicateDraft(
  source: Agent,
  prompt: null | PromptVersion,
): AgentDraft {
  const name = `${source.name} copy`
  return { ...draftFromAgent(source, prompt), name, slug: slugify(name) }
}

export function emptyDraft(): AgentDraft {
  return {
    icon: '',
    name: '',
    prompt: promptDraftFromVersion(null),
    settings: {
      claudeSettings: '',
      egressDestinations: [],
      githubAppBinding: '',
      kept: {},
      maxConcurrentTasks: '',
      memory: { enabled: false, read: '', write: '' },
      monthlyCostCap: '',
      plugins: [],
      requiredLabels: '',
      responseSla: '',
      secrets: '',
      taskBudget: '',
      taskTimeout: '',
    },
    slackChannel: '',
    slug: '',
    subagents: [],
    tags: [],
    team: '',
    tools: {},
  }
}

/** Format seconds as the short form the editor reads back: 90m, 2h. */
export function formatDuration(seconds: number): string {
  if (seconds % 86400 === 0) return `${seconds / 86400}d`
  if (seconds % 3600 === 0) return `${seconds / 3600}h`
  if (seconds % 60 === 0) return `${seconds / 60}m`
  return `${seconds}s`
}

/** Format USD with cents; `maxDigits` keeps more precision, for editing. */
export function formatMoney(value: number | string, maxDigits = 2): string {
  const n = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(n)) return String(value)
  return `$${n.toLocaleString('en-US', {
    maximumFractionDigits: maxDigits,
    minimumFractionDigits: 2,
  })}`
}

/** Whether a catalog `model_id` names a Claude model, which takes effort. */
export function isClaudeModel(modelId: null | string | undefined): boolean {
  return /claude/i.test(modelId ?? '')
}

export function isPromptChanged(
  draft: PromptDraft,
  baseline: null | PromptVersion,
): boolean {
  const before = promptDraftFromVersion(baseline)
  return (
    draft.system !== before.system ||
    (draft.model ?? null) !== (before.model ?? null) ||
    draft.effort !== storedEffort(baseline) ||
    JSON.stringify(managedParams(draft.params)) !==
      JSON.stringify(managedParams(before.params))
  )
}

/** The params keys that the editor controls, from the draft. */
export function managedParams(
  params: Record<ParamKey, ParamState>,
): Record<string, number | string> {
  const out: Record<string, number | string> = {}
  for (const key of Object.keys(PARAM_FIELDS).sort() as ParamKey[]) {
    const p = params[key]
    if (!p.on || p.value.trim() === '') continue
    out[PARAM_FIELDS[key]] = INTEGER_PARAMS.has(key) ? Number(p.value) : p.value
  }
  return out
}

/**
 * The tools in the form that the API stores: keys and environments in
 * sort order, and every field set. Two equal configurations give the
 * same JSON.
 */
export function normalizeTools(tools: AgentTools): AgentTools {
  const out: AgentTools = {}
  for (const key of Object.keys(tools).sort()) {
    const config = tools[key]
    out[key] = {
      approval: !!config.approval,
      environments: config.environments
        ? [...new Set(config.environments)].sort()
        : null,
      rate_limit: config.rate_limit ?? null,
    }
  }
  return out
}

/** Parse "30m", "2h", "1d", "45s"; a number with no unit is minutes. */
export function parseDuration(value: string): null | number {
  const match = /^\s*(\d+)\s*([smhd]?)\s*$/i.exec(value)
  if (!match) return null
  const n = Number(match[1])
  if (n <= 0) return null
  const unit = match[2].toLowerCase() || 'm'
  const factor = { d: 86400, h: 3600, m: 60, s: 1 }[unit] ?? 60
  return n * factor
}

/**
 * Parse "$1,200.50" to "1200.50"; return null when it is not money.
 * Up to 6 decimal places, the precision of the API.
 */
export function parseMoney(value: string): null | string {
  const cleaned = value.replace(/[$,\s]/g, '')
  if (!/^\d+(\.\d{1,6})?$/.test(cleaned)) return null
  return cleaned
}

/** Split `namespace/slug@label` into the prompt address. */
export function parsePromptRef(
  ref: string,
): null | { namespace: string; slug: string } {
  const match = /^([^/@]+)\/([^/@]+)(?:@.+)?$/.exec(ref)
  return match ? { namespace: match[1], slug: match[2] } : null
}

export function promptDraftFromVersion(
  version: null | PromptVersion,
): PromptDraft {
  const raw = (version?.params ?? {}) as Record<string, unknown>
  const params = {} as Record<ParamKey, ParamState>
  for (const key of Object.keys(PARAM_FIELDS) as ParamKey[]) {
    const stored = raw[PARAM_FIELDS[key]]
    params[key] =
      stored == null
        ? { on: false, value: PARAM_DEFAULTS[key] }
        : { on: true, value: String(stored) }
  }
  return {
    effort: isClaudeModel(version?.model_id)
      ? (storedEffort(version) ?? DEFAULT_EFFORT)
      : null,
    model: version?.model ?? null,
    params,
    system: version?.system ?? '',
  }
}

/**
 * The variables that imbi-api gives an agent's system prompt when a
 * runner claims a task. The renderer refuses a variable that the version
 * does not declare, so every version that the editor writes declares
 * these.
 */
export const AGENT_PROMPT_VARIABLES: Record<string, PromptVariable> = {
  agent: { description: 'The agent slug', required: false, type: 'str' },
  organization: {
    description: 'The organization slug',
    required: false,
    type: 'str',
  },
  project_slug: {
    description: 'The project slugs of the task, comma separated, or empty',
    required: false,
    type: 'str',
  },
  task: {
    description: 'The task id, such as T-42',
    required: false,
    type: 'str',
  },
}

/** The settings object of editor text, or null when the text is not
 * a JSON object. Empty text is no settings. */
export function parseSettingsText(text: string): ClaudeSettings | null {
  if (!text.trim()) return {}
  try {
    const value: unknown = JSON.parse(text)
    return value && typeof value === 'object' && !Array.isArray(value)
      ? (value as ClaudeSettings)
      : null
  } catch {
    return null
  }
}

/**
 * The body of the new prompt version. Fields that the agent editor does
 * not show (messages, tools, variables, other params) come from the
 * baseline version, so a save from here does not remove them.
 */
export function promptVersionBody(
  draft: PromptDraft,
  baseline: null | PromptVersion,
  summary: string,
): PromptVersionCreate {
  const kept = { ...(baseline?.params ?? {}) } as Record<string, unknown>
  for (const field of [
    ...Object.values(PARAM_FIELDS),
    EFFORT_FIELD,
    ...RETIRED_FIELDS,
  ])
    delete kept[field]
  const params = {
    ...kept,
    ...managedParams(draft.params),
    ...(draft.effort ? { [EFFORT_FIELD]: draft.effort } : {}),
    stop_sequences: baseline?.params?.stop_sequences ?? [],
  } as PromptParams
  return {
    messages: baseline?.messages ?? [],
    model: draft.model,
    params,
    questions: {},
    state: '',
    summary,
    system: draft.system,
    tools: baseline?.tools ?? [],
    variable_schema: {
      ...AGENT_PROMPT_VARIABLES,
      ...(baseline?.variable_schema ?? {}),
    },
  }
}

export function settingsFromDraft(draft: SettingsDraft): AgentSettings {
  const cap = draft.monthlyCostCap.trim()
    ? parseMoney(draft.monthlyCostCap)
    : null
  return {
    ...draft.kept,
    approval_tools: draft.kept.approval_tools ?? [],
    claude_settings: parseSettingsText(draft.claudeSettings) ?? {},
    denied_tools: draft.kept.denied_tools ?? [],
    egress_destinations: [...draft.egressDestinations].sort(),
    github_app_binding: draft.githubAppBinding.trim() || null,
    max_concurrent_tasks: draft.maxConcurrentTasks.trim()
      ? Number(draft.maxConcurrentTasks)
      : null,
    memory: {
      enabled: draft.memory.enabled,
      read: folderLines(draft.memory.read),
      write: folderLines(draft.memory.write),
    },
    monthly_cost_cap: cap,
    plugins: draft.plugins,
    required_labels: parseLabels(draft.requiredLabels),
    response_sla: draft.responseSla.trim() || null,
    // The grants decide what the agent may request; the stored list
    // is no longer edited, so a save clears it.
    secrets: [],
    task_budget: draft.taskBudget.trim() ? parseMoney(draft.taskBudget) : null,
    task_timeout_seconds: draft.taskTimeout.trim()
      ? parseDuration(draft.taskTimeout)
      : null,
  }
}

/** Claude Code settings as editor text: empty for none. */
export function settingsText(value?: ClaudeSettings | null): string {
  return value && Object.keys(value).length
    ? JSON.stringify(value, null, 2)
    : ''
}

/** A runner label, as the API accepts it. */
const RUNNER_LABEL = /^[a-z0-9][a-z0-9_.-]*$/

/** A duration as the API accepts it: Go style, with `d` and `w`. */
const RESPONSE_SLA = /^(?:\d+[smhdw])+$/

/** A `secret://` reference, as the secrets broker accepts it. */
const BINDING_REF = /^secret:\/\/[a-z0-9_]+\/[a-z0-9_]+(?:\/[a-z0-9_]+)*$/

/** The sorted, distinct labels in a comma-separated list. */
export function parseLabels(value: string): string[] {
  const labels = value
    .split(',')
    .map((l) => l.trim())
    .filter(Boolean)
  return [...new Set(labels)].sort()
}

/** Say in words what a save changes, for the agent version note. */
export function versionSummary(
  existing: Agent | null,
  draft: AgentDraft,
  promptVersion: null | number,
): string {
  if (!existing) return 'Created the agent'
  const before = draftFromAgent(existing, null)
  const changed: string[] = []
  if (before.name !== draft.name) changed.push('name')
  if (before.icon !== draft.icon) changed.push('icon')
  if (before.slackChannel !== draft.slackChannel) changed.push('Slack channel')
  if (before.team !== draft.team) changed.push('owner team')
  if (
    before.tags
      .map((t) => t.slug)
      .sort()
      .join() !==
    draft.tags
      .map((t) => t.slug)
      .sort()
      .join()
  )
    changed.push('labels')
  if (
    JSON.stringify(settingsFromDraft(before.settings)) !==
    JSON.stringify(settingsFromDraft(draft.settings))
  )
    changed.push('settings')
  if (
    JSON.stringify(normalizeTools(before.tools)) !==
    JSON.stringify(normalizeTools(draft.tools))
  )
    changed.push('tools')
  if (
    JSON.stringify(before.subagents) !==
    JSON.stringify(
      draft.subagents.map((s) => ({
        agent_id: s.agent_id,
        instructions: s.instructions,
      })),
    )
  )
    changed.push('subagents')
  const parts: string[] = []
  if (changed.length) parts.push(`Changed ${changed.join(', ')}`)
  if (promptVersion !== null) parts.push(`prompt v${promptVersion}`)
  return parts.length ? parts.join('; ') : 'Saved'
}

export function wordCount(text: string): number {
  return text.split(/\s+/).filter(Boolean).length
}

/** The folders of a text field, one on each line. */
function folderLines(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
}

/** The effort level that a prompt version stores, if it is valid. */
function storedEffort(version: null | PromptVersion): Effort | null {
  const value = (version?.params as Record<string, unknown> | undefined)?.[
    EFFORT_FIELD
  ]
  return EFFORT_LEVELS.find((level) => level === value) ?? null
}
