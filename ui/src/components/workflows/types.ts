import type { components } from '@/types/api-generated'

// Workflow API types (ADR 0021), from the generated OpenAPI schema.

/** A value of a plugin step field, from the plugin (ADR 0032). */
export type Choice = Schemas['Choice']
export type ChoicesRequest = Schemas['ChoicesRequest']

/** A JSON Schema object. The API types the step schemas as `dict[str, Any]`. */
export interface JsonSchema {
  $defs?: Record<string, JsonSchema>
  $ref?: string
  additionalProperties?: boolean | JsonSchema
  anyOf?: JsonSchema[]
  default?: unknown
  description?: string
  enum?: unknown[]
  items?: JsonSchema
  maxLength?: number
  patternProperties?: Record<string, JsonSchema>
  properties?: Record<string, JsonSchema>
  required?: string[]
  title?: string
  type?: string
  'x-imbi-choices'?: boolean
  'x-imbi-depends-on'?: string[]
  'x-imbi-manual-inputs'?: string
  'x-imbi-manual-trigger'?: string
  'x-imbi-plugin'?: string
  'x-imbi-shown-when'?: Record<string, string>
  'x-imbi-slack-channel'?: boolean
  'x-imbi-source'?: string
}
export type OrgRun = Schemas['OrgRun']
export type OrgRunCount = Schemas['OrgRunCount']
export type RunStatus = WorkflowRun['status']

export type ScriptPreviewRequest = Schemas['ScriptPreview']
export type ScriptPreviewResult = Schemas['ScriptPreviewResult']

export type SideEffectResolve = Schemas['SideEffectResolve']

export type StaleSideEffect = Schemas['StaleSideEffect']
export type StepCategory = StepType['category']
export type StepRun = Schemas['StepRun']
export type StepRunStatus = StepRun['status']

export type StepType = Omit<
  Schemas['StepType'],
  'output_schema' | 'params_schema'
> & {
  output_schema: JsonSchema
  params_schema: JsonSchema
}
export type TestRunResult = Schemas['TestRunResult']
export type ValidationIssue = Schemas['ValidationIssue']
export type ValidationResult = Schemas['ValidationResult']
export type Workflow = Schemas['Workflow']
/** The editor state: a save body with the tags as chips. */
export type WorkflowDraft = Omit<WorkflowWrite, 'tags'> & {
  tags: Schemas['TagRef'][]
}
export type WorkflowEdge = Schemas['Edge']
export type WorkflowGraph = Schemas['Graph']
export type WorkflowNode = Schemas['Node']
export type WorkflowRun = Schemas['Run']
export type WorkflowRunDetail = Schemas['RunDetail']
export type WorkflowStatus = Schemas['WorkflowSummary']['status']
export type WorkflowSummary = Schemas['WorkflowSummary']
export type WorkflowVersion = Schemas['WorkflowVersion']

/** The body of a save; the editor always sends the graph and settings. */
export type WorkflowWrite = Required<Schemas['WorkflowSave']>

type Schemas = components['schemas']
