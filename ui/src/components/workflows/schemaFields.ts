import { conditionMode, operatorLabel } from './conditions'
import type { JsonSchema } from './types'

// Turns a step type's `params_schema` into inspector form fields.

const FIELD_SOURCES = [
  'agent',
  'environment',
  'integration',
  'model',
  'project',
  'project_type',
  'swarm',
  'team',
  'webhook',
  'workflow',
] as const

/** Live data that a select field takes its options from. */
export type FieldSource = (typeof FIELD_SOURCES)[number]

export type ParamField =
  | (FieldBase & {
      /** Any names, such as HTTP header names; else Python names. */
      anyNames: boolean
      kind: 'inputs'
    })
  | (FieldBase & {
      dependsOn: string[]
      kind: 'choices'
      multiple: boolean
      /** The plugin step name, for the choices endpoint (ADR 0032). */
      step: string
    })
  | (FieldBase & { kind: 'multiline'; mono: boolean })
  | (FieldBase & { kind: 'slackChannel'; multiple: boolean })
  | (FieldBase & {
      kind: 'source' | 'sourceList'
      plugin?: string
      source: FieldSource
    })
  | (FieldBase & {
      kind: 'workflowInputs' | 'workflowTrigger'
      target: string
    })
  | (FieldBase & {
      kind:
        | 'boolean'
        | 'code'
        | 'json'
        | 'list'
        | 'number'
        | 'outputFields'
        | 'recipients'
        | 'secretAuth'
        | 'secrets'
        | 'text'
    })
  | (FieldBase & {
      kind:
        | 'cases'
        | 'checks'
        | 'conditionMode'
        | 'conditions'
        | 'manualInputs'
        | 'select'
      options: { label: string; value: string }[]
    })

interface FieldBase {
  default?: unknown
  description?: string
  label: string
  name: string
  required: boolean
  /** Shown only while each named param has its value. */
  shownWhen?: Record<string, string>
}

// Parameters that hold the graph node id (or, for environments, the
// slug) of a live record, by name. They match the W1 step registry.
const SOURCES: Record<string, FieldSource> = {
  agent_id: 'agent',
  environment: 'environment',
  from_environment: 'environment',
  model_id: 'model',
  project_id: 'project',
  webhook_id: 'webhook',
}

const MULTILINE = new Set([
  'body',
  'callout',
  'context',
  'filter',
  'instruction',
  'prompt',
  'release_notes',
  'text',
])
const MONO = new Set(['filter'])

/** Whether a field with `shownWhen` applies to the current params. A
 * missing param, or one outside its field's options, counts as the
 * default of its field. */
export function isShown(
  field: ParamField,
  fields: ParamField[],
  params: Record<string, unknown>,
): boolean {
  return Object.entries(field.shownWhen ?? {}).every(
    ([name, expected]) =>
      controllingValue(
        fields.find((candidate) => candidate.name === name),
        params[name],
      ) === expected,
  )
}

/** `rawParams` names the params that are never templates (`raw_params`
 * of the step type), such as a script's code. `stepType` is the type of
 * the step, which a plugin field with choices and the condition step
 * need. */
export function paramFields(
  schema: JsonSchema,
  rawParams: readonly string[] = [],
  stepType = '',
): ParamField[] {
  const required = new Set(schema.required ?? [])
  const condition = stepType === 'condition'
  const properties = Object.entries(schema.properties ?? {}).filter(
    ([name]) => !condition || name !== 'match',
  )
  return properties.map(([name, raw]) => {
    const prop = resolve(schema, raw)
    const shownWhen = prop['x-imbi-shown-when']
    // Pydantic titles every property ("Model Id"), so the label comes
    // from the name instead.
    const base: FieldBase = {
      description: prop.description,
      label: humanize(name),
      name,
      required: required.has(name),
    }
    if (shownWhen) base.shownWhen = shownWhen
    if (prop['x-imbi-slack-channel']) {
      const multiple = prop.type === 'array'
      return { ...base, kind: 'slackChannel', multiple }
    }
    const source = prop['x-imbi-source']
    if (isFieldSource(source)) {
      const kind = prop.type === 'array' ? 'sourceList' : 'source'
      return { ...base, kind, plugin: prop['x-imbi-plugin'], source }
    }
    const target = prop['x-imbi-manual-inputs']
    if (target) return { ...base, kind: 'workflowInputs', target }
    const triggerTarget = prop['x-imbi-manual-trigger']
    if (triggerTarget) {
      return { ...base, kind: 'workflowTrigger', target: triggerTarget }
    }
    if (prop['x-imbi-choices']) {
      return {
        ...base,
        dependsOn: prop['x-imbi-depends-on'] ?? [],
        kind: 'choices',
        multiple: prop.type === 'array',
        step: stepType,
      }
    }
    if (SOURCES[name]) return { ...base, kind: 'source', source: SOURCES[name] }
    if (name === 'output_fields') return { ...base, kind: 'outputFields' }
    if (stepType === 'http' && name === 'secrets') {
      return { ...base, kind: 'secrets' }
    }
    if (stepType === 'http' && name === 'auth') {
      return { ...base, kind: 'secretAuth' }
    }
    if (rawParams.includes(name) && prop.type === 'string') {
      return { ...base, kind: 'code' }
    }
    // A free-form map (a script's inputs, the custom fields of an agent
    // step's ticket) maps names to values; a manual trigger's inputs are
    // a list of declarations.
    if (
      prop.type === 'object' &&
      (prop.additionalProperties !== undefined || prop.patternProperties) &&
      !prop.properties
    ) {
      return { ...base, anyNames: stepType === 'http', kind: 'inputs' }
    }
    if (name === 'inputs' && prop.items) {
      const item = resolve(schema, prop.items)
      const type = resolve(schema, item.properties?.type ?? {})
      return {
        ...base,
        kind: 'manualInputs',
        options: enumOptions(type.enum ?? []),
      }
    }
    // A select or the condition mode can decide which other fields show
    // (`shownWhen`).
    if (prop.enum && prop.default != null) base.default = prop.default
    const conditionParam = condition && conditionField(schema, prop, base)
    if (conditionParam) return conditionParam
    if (prop.enum) {
      return { ...base, kind: 'select', options: enumOptions(prop.enum) }
    }
    if (prop.type === 'boolean') return { ...base, kind: 'boolean' }
    if (prop.type === 'integer' || prop.type === 'number') {
      return { ...base, kind: 'number' }
    }
    if (prop.type === 'array' && prop.items) {
      const item = resolve(schema, prop.items)
      if (item.enum) {
        return { ...base, kind: 'checks', options: enumOptions(item.enum) }
      }
      if (item.type === 'string') return { ...base, kind: 'list' }
      if (item.properties?.kind && item.properties.id) {
        return { ...base, kind: 'recipients' }
      }
    }
    if (prop.type === 'string') {
      if (MULTILINE.has(name)) {
        return { ...base, kind: 'multiline', mono: MONO.has(name) }
      }
      return { ...base, kind: 'text' }
    }
    return { ...base, kind: 'json' }
  })
}

/** One line about a node's params for its row. */
export function paramSummary(
  params: Record<string, unknown>,
  stepType = '',
): string {
  if (stepType === 'condition') {
    const name = conditionMode(params) === 'case' ? 'cases' : 'conditions'
    return paramSummary({ [name]: listOf(params[name]) })
  }
  if (stepType === 'http') {
    const method = typeof params.method === 'string' ? params.method : 'GET'
    const url = typeof params.url === 'string' ? params.url : ''
    return `${method} ${url}`.trim()
  }
  const parts: string[] = []
  for (const [name, value] of Object.entries(params)) {
    if (Array.isArray(value)) {
      parts.push(`${value.length} ${countLabel(name, value.length)}`)
    } else if (
      // Ids of live records read as noise on the card.
      (typeof value === 'string' && value.trim() && !name.endsWith('_id')) ||
      typeof value === 'number'
    ) {
      parts.push(String(value).split('\n')[0])
    }
    if (parts.length === 2) break
  }
  return parts.join(' · ')
}

function conditionField(
  schema: JsonSchema,
  prop: JsonSchema,
  base: FieldBase,
): null | ParamField {
  if (base.name === 'mode' && prop.enum) {
    return { ...base, kind: 'conditionMode', options: enumOptions(prop.enum) }
  }
  if (base.name === 'conditions' && prop.items) {
    return {
      ...base,
      kind: 'conditions',
      options: operatorOptions(schema, prop),
    }
  }
  if (base.name === 'cases' && prop.items) {
    const item = resolve(schema, prop.items)
    const conditions = resolve(schema, item.properties?.conditions ?? {})
    return {
      ...base,
      kind: 'cases',
      options: operatorOptions(schema, conditions),
    }
  }
  return null
}

function controllingValue(
  controller: ParamField | undefined,
  value: unknown,
): unknown {
  const options = controller && 'options' in controller && controller.options
  const known =
    value != null &&
    (!options || options.some((option) => option.value === value))
  return known ? value : controller?.default
}

function countLabel(name: string, count: number): string {
  const label = name.replace(/_/g, ' ')
  return count === 1 ? label.replace(/(?<=ch|sh|x)es$|s$/, '') : label
}

function enumOptions(values: unknown[]): { label: string; value: string }[] {
  return values.map((v) => ({ label: humanize(String(v)), value: String(v) }))
}

function humanize(name: string): string {
  const words = name.replace(/_id$/, '').replace(/_/g, ' ')
  return words.charAt(0).toUpperCase() + words.slice(1)
}

function isFieldSource(value: unknown): value is FieldSource {
  return FIELD_SOURCES.includes(value as FieldSource)
}

function listOf(value: unknown): unknown[] {
  return Array.isArray(value) ? value : []
}

function operatorOptions(
  schema: JsonSchema,
  conditions: JsonSchema,
): { label: string; value: string }[] {
  const item = resolve(schema, conditions.items ?? {})
  const operator = resolve(schema, item.properties?.operator ?? {})
  return (operator.enum ?? []).map((value) => ({
    label: operatorLabel(String(value)),
    value: String(value),
  }))
}

/** Follow a local `$ref`, and take the non-null branch of `X | None`. */
function resolve(root: JsonSchema, prop: JsonSchema): JsonSchema {
  if (prop.$ref) {
    // Keep the keys of the property, such as `x-imbi-choices`: Pydantic
    // puts `json_schema_extra` next to the `$ref`, not in the definition.
    const def = root.$defs?.[prop.$ref.replace('#/$defs/', '')]
    return def ? { ...prop, ...def, $ref: undefined } : prop
  }
  const branch = prop.anyOf?.find((s) => s.type !== 'null')
  return branch ? { ...prop, ...branch, anyOf: undefined } : prop
}

// A resource id is a literal id or one plain reference, as the API's
// validation requires: anything else could render an id of another org.
const PLAIN_REFERENCE =
  /^\{\{\s*[a-z][a-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+\s*\}\}$/
const TEMPLATE_MARKERS = ['{{', '{%', '{#']

/** The project that the gateway matched to a webhook delivery. */
export const TRIGGER_PROJECT = '{{ trigger.project }}'

export function hasTemplate(value: string): boolean {
  return TEMPLATE_MARKERS.some((m) => value.includes(m))
}

export function isIdOrReference(value: string): boolean {
  return !hasTemplate(value) || PLAIN_REFERENCE.test(value)
}
