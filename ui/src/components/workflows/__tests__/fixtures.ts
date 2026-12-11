import type {
  OrgRun,
  OrgRunCount,
  StepType,
  Workflow,
  WorkflowNode,
  WorkflowRun,
} from '../types'

export const RUN: WorkflowRun = {
  cancel_requested: false,
  closed_at: null,
  created_at: '2026-10-12T00:00:00Z',
  dedupe_key: null,
  duplicate_of: null,
  error: null,
  id: '3f1c2a9e-0000-4000-8000-000000000001',
  log_archived_at: null,
  origin: {},
  origin_id: 'gavin@example.com',
  origin_kind: 'human',
  payload: {},
  started_at: null,
  status: 'queued',
  trigger_node_id: 'a',
  version: 2,
}

export const STEP_TYPES: StepType[] = [
  stepType({
    category: 'trigger',
    description: 'Started from Imbi',
    label: 'Manual run',
    params_schema: { properties: {}, type: 'object' },
    trigger: true,
    type: 'manual',
  }),
  stepType(),
  stepType({
    description: 'A model picks the branch',
    label: 'Model decision',
    params_schema: {
      properties: {
        branches: { items: { type: 'string' }, type: 'array' },
        prompt: { type: 'string' },
      },
      required: ['prompt'],
      type: 'object',
    },
    ports: null,
    type: 'model_decision',
  }),
  stepType({
    category: 'action',
    description: 'Ship a release',
    label: 'Deploy',
    ports: ['Succeeded', 'Failed'],
    type: 'deploy',
  }),
  stepType({
    category: 'action',
    description: 'Gives an agent a task and waits for its outcome.',
    label: 'Agent task',
    params_schema: {
      properties: {
        agent_id: { type: 'string' },
        instruction: { type: 'string' },
      },
      required: ['agent_id', 'instruction'],
      type: 'object',
    },
    ports: ['Succeeded', 'Failed'],
    type: 'agent',
  }),
]

const CONDITION_VALUE = {
  anyOf: [
    { type: 'string' },
    { type: 'integer' },
    { type: 'number' },
    { type: 'boolean' },
    { items: {}, type: 'array' },
    { type: 'object' },
    { type: 'null' },
  ],
}

const MATCH = { default: 'all', enum: ['all', 'any'], type: 'string' }

export const CONDITION: StepType = stepType({
  description:
    'Compares values. Boolean mode takes the True or the False port. ' +
    'Case mode takes the port of the first case that holds, else No match.',
  label: 'Condition',
  params_schema: {
    $defs: {
      Case: {
        properties: {
          conditions: {
            items: { $ref: '#/$defs/Condition' },
            type: 'array',
          },
          label: {
            anyOf: [{ maxLength: 40, type: 'string' }, { type: 'null' }],
            default: null,
          },
          match: MATCH,
        },
        required: ['conditions'],
        type: 'object',
      },
      Condition: {
        properties: {
          a: CONDITION_VALUE,
          b: { ...CONDITION_VALUE, default: null },
          operator: {
            enum: ['equals', 'greater_than', 'is_empty'],
            type: 'string',
          },
        },
        required: ['a', 'operator'],
        type: 'object',
      },
    },
    properties: Object.fromEntries([
      [
        'mode',
        { default: 'boolean', enum: ['boolean', 'case'], type: 'string' },
      ],
      [
        'conditions',
        {
          items: { $ref: '#/$defs/Condition' },
          type: 'array',
          'x-imbi-shown-when': { mode: 'boolean' },
        },
      ],
      ['match', { ...MATCH, 'x-imbi-shown-when': { mode: 'boolean' } }],
      [
        'cases',
        {
          items: { $ref: '#/$defs/Case' },
          type: 'array',
          'x-imbi-shown-when': { mode: 'case' },
        },
      ],
      ['ignore_case', { default: false, type: 'boolean' }],
    ]),
    type: 'object',
  },
  ports: ['True', 'False'],
  type: 'condition',
})

/** The script step's schema, as Pydantic writes it (ADR 0027). */
export const SCRIPT: StepType = stepType({
  description: 'Runs Python in a sandbox and returns a structured result.',
  label: 'Script',
  params_schema: {
    $defs: {
      OutputField: {
        properties: { name: { type: 'string' }, type: { type: 'string' } },
        required: ['name', 'type'],
        type: 'object',
      },
    },
    properties: {
      branches: { default: [], items: { type: 'string' }, type: 'array' },
      code: { type: 'string' },
      inputs: { additionalProperties: true, default: {}, type: 'object' },
      output_fields: {
        items: { $ref: '#/$defs/OutputField' },
        type: 'array',
      },
    },
    required: ['code', 'output_fields'],
    type: 'object',
  },
  ports: null,
  raw_params: ['code'],
  type: 'script',
})

export const RUN_WORKFLOW: StepType = stepType({
  category: 'action',
  label: 'Run workflow',
  params_schema: {
    properties: {
      inputs: {
        default: {},
        type: 'object',
        'x-imbi-manual-inputs': 'workflow',
      },
      trigger: {
        anyOf: [{ type: 'string' }, { type: 'null' }],
        default: null,
        'x-imbi-manual-trigger': 'workflow',
      },
      wait: { default: true, type: 'boolean' },
      workflow: {
        type: 'string',
        'x-imbi-source': 'workflow',
      },
    },
    required: ['workflow'],
    type: 'object',
  },
  ports: ['Succeeded', 'Failed'],
  type: 'run_workflow',
})

/** The shape `model_json_schema()` gives for the HTTP request params. */
export const HTTP: StepType = stepType({
  category: 'action',
  label: 'HTTP request',
  params_schema: {
    $defs: {
      JsonValue: {},
      OutputField: {
        properties: { name: { type: 'string' }, type: { type: 'string' } },
        required: ['name', 'type'],
        type: 'object',
      },
      Secret: {
        properties: {
          header: { default: 'Authorization', type: 'string' },
          prefix: { default: 'Bearer ', type: 'string' },
          purpose: { type: 'string' },
          reference: { type: 'string' },
        },
        required: ['reference', 'purpose'],
        type: 'object',
      },
    },
    properties: {
      auth: { anyOf: [{ type: 'string' }, { type: 'null' }], default: null },
      body: { $ref: '#/$defs/JsonValue', default: null },
      headers: {
        default: {},
        patternProperties: { '^[A-Za-z-]{1,128}$': { type: 'string' } },
        type: 'object',
      },
      method: {
        default: 'GET',
        enum: ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE'],
        type: 'string',
      },
      output_fields: {
        default: [],
        items: { $ref: '#/$defs/OutputField' },
        type: 'array',
      },
      project_id: {
        anyOf: [{ type: 'string' }, { type: 'null' }],
        default: null,
      },
      query: {
        additionalProperties: { type: 'string' },
        default: {},
        type: 'object',
      },
      secrets: {
        default: {},
        patternProperties: {
          '^[a-z][a-z0-9_]*$': { $ref: '#/$defs/Secret' },
        },
        type: 'object',
      },
      url: { type: 'string' },
    },
    required: ['url'],
    type: 'object',
  },
  ports: ['Succeeded', 'Failed'],
  raw_params: ['secrets', 'auth'],
  type: 'http',
})

export const TYPES = Object.fromEntries(STEP_TYPES.map((t) => [t.type, t]))

export function node(overrides: Partial<WorkflowNode> = {}): WorkflowNode {
  return {
    id: 'n1',
    join: 'any',
    key: 'wait',
    params: {},
    position: { x: 0, y: 0 },
    title: 'Wait',
    type: 'wait',
    ...overrides,
  }
}

/** A failed run of `deploy-guard` whose agent step gave `reason`. */
export function orgRun(
  reason: null | string,
  overrides: Partial<OrgRun> = {},
): OrgRun {
  return {
    ...RUN,
    closed_at: RUN.created_at,
    failure: {
      attempt: 1,
      error: null,
      node_key: 'review',
      node_type: 'agent',
      outcome: 'failed_external',
      reason,
      summary: null,
      task_id: 'T-9',
      title: 'Review',
    },
    reason,
    status: 'failed',
    stuck: false,
    workflow_name: 'Deploy guard',
    workflow_slug: 'deploy-guard',
    ...overrides,
  }
}

/** A count of failed runs of `deploy-guard` whose agent step gave
 * `reason`. */
export function runCount(
  reason: null | string,
  overrides: Partial<OrgRunCount> = {},
): OrgRunCount {
  return {
    count: 1,
    last: RUN.created_at,
    origin_kind: RUN.origin_kind,
    outcome: reason ? 'failed_external' : null,
    reason,
    status: 'failed',
    stuck: false,
    title: reason ? 'Review' : null,
    workflow_name: 'Deploy guard',
    workflow_slug: 'deploy-guard',
    ...overrides,
  }
}

export function stepType(overrides: Partial<StepType> = {}): StepType {
  return {
    category: 'logic',
    description: 'Pause for a time',
    idempotent: true,
    label: 'Wait',
    output_schema: {},
    params_schema: {
      properties: { duration: { default: '10m', type: 'string' } },
      required: ['duration'],
      type: 'object',
    },
    ports: [''],
    raw_params: [],
    retries: 0,
    sample_output: {},
    side_effect: false,
    timeout_seconds: null,
    trigger: false,
    type: 'wait',
    ...overrides,
  }
}

export function workflow(overrides: Partial<Workflow> = {}): Workflow {
  return {
    activated_at: null,
    activated_by: null,
    active_trigger_types: ['manual'],
    active_version: null,
    agent_ids: [],
    bindings: [],
    created_at: '2026-10-12T00:00:00Z',
    created_by: 'gavin@example.com',
    description: 'Ships and checks a deploy.',
    id: '00000000-0000-4000-8000-000000000001',
    latest_version: 2,
    name: 'Deploy guard',
    owner_team_name: 'Platform',
    owner_team_slug: 'platform',
    slug: 'deploy-guard',
    starred: false,
    status: 'draft',
    tags: [],
    trigger_types: ['manual'],
    updated_at: '2026-10-12T00:00:00Z',
    version: {
      created_at: '2026-10-12T00:00:00Z',
      created_by: 'gavin@example.com',
      graph: {
        edges: [{ port: 0, source: 'a', target: 'b' }],
        nodes: [
          node({ id: 'a', key: 'start', title: 'Start', type: 'manual' }),
          node({
            id: 'b',
            key: 'settle',
            position: { x: 320, y: 0 },
            title: 'Let traffic settle',
          }),
        ],
      },
      settings: {
        concurrency_key: null,
        concurrency_mode: 'unlimited',
        dedupe_key: null,
        dedupe_window_seconds: null,
        max_run_time_seconds: 3600,
        notify_ticket_on_failure: false,
        on_failure: 'notify_owner_team',
      },
      validation: { issues: [] },
      version: 2,
    },
    ...overrides,
  }
}
