import { describe, expect, it } from 'vitest'

import {
  childRunPath,
  duplicateOf,
  failureCauses,
  failureReason,
  formatDuration,
  manualTrigger,
  originLabel,
  parentRunPath,
  runResults,
  stepNodeId,
  swarmRun,
  testResults,
  windowDays,
  windowSeconds,
  workflowFailures,
} from '../runs'
import { node, orgRun, RUN, runCount, TYPES } from './fixtures'

const CHILD = {
  ...RUN,
  origin: {
    kind: 'workflow',
    parent_node_id: 'n1',
    parent_run_id: 'r-parent',
    parent_workflow: 'triage',
  },
  origin_id: 'r-parent',
  origin_kind: 'workflow',
}

describe('runs', () => {
  it('maps the step of a For each item to its node', () => {
    const ids = new Set(['each', 'tell', 'x.1'])
    expect(stepNodeId('tell.0', ids)).toBe('tell')
    expect(stepNodeId('tell.12', ids)).toBe('tell')
    expect(stepNodeId('each', ids)).toBe('each')
    expect(stepNodeId('x.1', ids)).toBe('x.1')
    expect(stepNodeId('other.1', ids)).toBe('other.1')
  })

  it('takes the agent reason, then the step error, then the run error', () => {
    const run = orgRun('logzio_api_unauthorized')
    expect(failureReason(run)).toBe('logzio_api_unauthorized')
    expect(
      failureReason({
        ...run,
        failure: { ...run.failure!, error: 'ConnectError', reason: null },
      }),
    ).toBe('ConnectError')
    expect(failureReason({ ...run, error: 'timeout', failure: null })).toBe(
      'timeout',
    )
    expect(failureReason({ ...run, failure: null, status: 'timed_out' })).toBe(
      'timed_out',
    )
    expect(failureReason({ ...run, status: 'succeeded' })).toBeNull()
  })

  it('takes the outcome of the newest failure of a reason', () => {
    const [cause] = failureCauses([
      runCount('checkout_refused', {
        last: '2026-10-12T01:00:00Z',
        outcome: 'failed_external',
      }),
      runCount('checkout_refused', {
        last: '2026-10-12T02:00:00Z',
        outcome: 'failed_internal',
      }),
    ])
    expect(cause.outcome).toBe('failed_internal')
  })

  it('groups failed runs by reason, the most frequent first', () => {
    const runs = [
      runCount('model_key_unavailable', { last: '2026-10-12T03:00:00Z' }),
      runCount('checkout_refused', {
        count: 2,
        last: '2026-10-12T02:00:00Z',
      }),
      runCount('checkout_refused', {
        last: '2026-10-12T01:00:00Z',
        title: 'Writer',
        workflow_name: 'Standards',
        workflow_slug: 'standards',
      }),
      // More runs than the list returns (#769).
      runCount(null, { count: 600, status: 'succeeded' }),
    ]
    expect(failureCauses(runs)).toEqual([
      {
        count: 3,
        last: '2026-10-12T02:00:00Z',
        outcome: 'failed_external',
        reason: 'checkout_refused',
        steps: 'Review ×2, Writer ×1',
        workflows: ['Deploy guard', 'Standards'],
      },
      {
        count: 1,
        last: '2026-10-12T03:00:00Z',
        outcome: 'failed_external',
        reason: 'model_key_unavailable',
        steps: 'Review',
        workflows: ['Deploy guard'],
      },
    ])
    expect(workflowFailures(runs)).toEqual({
      'deploy-guard': {
        failed: 3,
        others: 1,
        top: 'checkout_refused',
        topCount: 2,
        total: 603,
      },
      standards: {
        failed: 1,
        others: 0,
        top: 'checkout_refused',
        topCount: 1,
        total: 1,
      },
    })
  })

  it('finds no inherited value for a slug such as constructor', () => {
    const found = workflowFailures([
      runCount('checkout_refused', { workflow_slug: 'constructor' }),
    ])
    expect(found.constructor.failed).toBe(1)
    expect(workflowFailures([])['toString']).toBeUndefined()
  })

  it('converts the dedupe window between days and seconds', () => {
    expect(windowDays(null)).toBe('')
    expect(windowDays(1_209_600)).toBe('14')
    expect(windowDays(43_200)).toBe('0.5')
    expect(windowSeconds('')).toBeNull()
    expect(windowSeconds('14')).toBe(1_209_600)
    expect(windowSeconds('0.5')).toBe(43_200)
    expect(windowSeconds('0')).toBeUndefined()
    expect(windowSeconds('-1')).toBeUndefined()
  })

  it('names the run that a skipped run repeats', () => {
    expect(duplicateOf({ duplicate_of: 'abc', status: 'skipped' })).toBe('abc')
    expect(duplicateOf({ duplicate_of: null, status: 'skipped' })).toBeNull()
    expect(duplicateOf({ duplicate_of: 'abc', status: 'queued' })).toBeNull()
  })

  it('formats durations', () => {
    expect(formatDuration(null)).toBe('—')
    expect(formatDuration(850)).toBe('850 ms')
    expect(formatDuration(12_000)).toBe('12 s')
    expect(formatDuration(184_000)).toBe('3 m 4 s')
    expect(formatDuration(7_500_000)).toBe('2 h 5 m')
  })

  it('names the branch a run step took', () => {
    const graph = {
      edges: [],
      nodes: [node({ id: 'd', type: 'deploy' })],
    }
    const results = runResults(
      [
        {
          attempt: 2,
          error: 'timeout',
          finished_at: '2026-10-12T00:00:05Z',
          input: null,
          node_id: 'd',
          node_key: 'deploy',
          node_type: 'deploy',
          output: null,
          port: 1,
          started_at: '2026-10-12T00:00:01Z',
          status: 'failed',
          title: 'Deploy',
        },
      ],
      graph,
      TYPES,
    )
    expect(results.d).toMatchObject({
      branch: 'Failed',
      durationMs: 4000,
      error: 'timeout',
      status: 'failed',
    })
  })

  it('names the case a condition step took after the cases move', () => {
    const graph = {
      edges: [],
      nodes: [
        node({
          id: 'c',
          params: {
            cases: [
              { conditions: [], label: 'Staging', match: 'all' },
              { conditions: [], label: 'Prod', match: 'all' },
            ],
            mode: 'case',
          },
          type: 'condition',
        }),
      ],
    }
    const step = {
      attempt: 1,
      error: null,
      finished_at: '2026-10-12T00:00:01Z',
      input: null,
      node_id: 'c',
      node_key: 'condition',
      node_type: 'condition',
      output: {
        case: 'Prod',
        cases: [{ conditions: [], label: 'Prod', match: 'all', result: true }],
        conditions: [],
        result: true,
      },
      port: 0,
      started_at: '2026-10-12T00:00:00Z',
      status: 'succeeded' as const,
      title: 'Condition',
    }
    const noMatch = {
      ...step,
      node_id: 'c',
      output: { ...step.output, case: null, result: false },
      port: 2,
    }
    expect(runResults([step], graph, TYPES).c.branch).toBe('Prod')
    expect(runResults([noMatch], graph, TYPES).c.branch).toBe('No match')
  })

  it('marks the skipped nodes of a test run', () => {
    const results = testResults({
      skipped: ['x'],
      steps: [
        {
          key: 'a',
          node_id: 'a',
          output: { ok: true },
          port: 0,
          port_name: '',
          title: 'A',
          type: 'wait',
        },
      ],
    })
    expect(results.a).toMatchObject({ branch: null, status: 'succeeded' })
    expect(results.x.status).toBe('skipped')
  })

  it('reads the inputs of the manual trigger', () => {
    expect(manualTrigger({ edges: [], nodes: [node()] })).toBeNull()
    const trigger = manualTrigger({
      edges: [],
      nodes: [
        node({
          id: 't',
          params: {
            inputs: [{ name: 'version' }, { name: 'n', type: 'number' }],
          },
          type: 'manual',
        }),
      ],
    })
    expect(trigger).toEqual({
      id: 't',
      inputs: [
        { name: 'version', type: 'string' },
        { name: 'n', type: 'number' },
      ],
    })
  })

  it('reads the manual trigger that the id names', () => {
    const graph = {
      edges: [],
      nodes: [
        node({ id: 'm1', params: { inputs: [{ name: 'a' }] }, type: 'manual' }),
        node({ id: 'm2', params: { inputs: [{ name: 'b' }] }, type: 'manual' }),
      ],
    }
    expect(manualTrigger(graph, 'm2')?.inputs).toEqual([
      { name: 'b', type: 'string' },
    ])
    expect(manualTrigger(graph, 'nope')).toBeNull()
  })

  it('names the workflow that started a run', () => {
    expect(originLabel(CHILD)).toBe('Started by workflow triage')
  })

  it('names the parent run when the origin has no parent workflow', () => {
    expect(originLabel({ ...CHILD, origin: {} })).toBe(
      'Started by workflow r-parent',
    )
  })

  it('links a run started by a workflow to the run that started it', () => {
    expect(parentRunPath(CHILD)).toBe('/agents/workflows/triage/runs/r-parent')
    expect(parentRunPath(RUN)).toBeNull()
  })

  it('links a Run workflow step to the run it started', () => {
    expect(
      childRunPath({ child_run: { run_id: 'r-child', workflow: 'fix' } }),
    ).toBe('/agents/workflows/fix/runs/r-child')
    expect(childRunPath({ child_run: null })).toBeNull()
  })
})

describe('swarmRun', () => {
  it('links the swarm run of a run_swarm step and lists its counts', () => {
    const output = {
      cancelled: 0,
      conflict: 0,
      failed: 9,
      interrupted: 0,
      run_id: 'r-1',
      skipped: 0,
      state: 'finished',
      succeeded: 180,
      swarm: 'py 3.12',
    }
    expect(swarmRun({ node_type: 'run_swarm', output })).toEqual({
      counts: '180 succeeded · 9 failed',
      path: '/agents/swarms/py%203.12/runs/r-1',
    })
    expect(swarmRun({ node_type: 'run_swarm', output: null })).toBeNull()
    expect(swarmRun({ node_type: 'agent', output })).toBeNull()
  })
})
