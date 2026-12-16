import { describe, expect, it } from 'vitest'

import {
  canConnect,
  createNode,
  currentIssues,
  duplicateNode,
  insertNode,
  keyFromTitle,
  portsOf,
  removeNode,
  replacePorts,
  spliceNode,
  uniqueKey,
  updateNode,
} from '../graph'
import type { WorkflowGraph } from '../types'
import { CONDITION, node, SCRIPT, STEP_TYPES, TYPES } from './fixtures'

const [manual, wait, decision] = STEP_TYPES

describe('createNode', () => {
  it('takes defaults from the schema and a key from the label', () => {
    const n = createNode({ edges: [], nodes: [] }, wait, { x: 40, y: 0 })
    expect(n.params).toEqual({ duration: '10m' })
    expect(n.key).toBe('wait')
    expect(n.position).toEqual({ x: 40, y: 0 })
  })

  it('gives a branching type two branches', () => {
    const n = createNode({ edges: [], nodes: [] }, decision, { x: 0, y: 0 })
    expect(n.params.branches).toEqual(['Yes', 'No'])
  })

  it('suffixes the key when another node has it', () => {
    const graph: WorkflowGraph = {
      edges: [],
      nodes: [node({ id: 'a', key: 'wait' }), node({ id: 'b', key: 'wait_2' })],
    }
    expect(createNode(graph, wait, { x: 0, y: 0 }).key).toBe('wait_3')
  })
})

describe('keys', () => {
  it('slugs a title and starts it with a letter', () => {
    expect(keyFromTitle('Let traffic settle!')).toBe('let_traffic_settle')
    expect(keyFromTitle('2nd deploy')).toBe('step_2nd_deploy')
    expect(keyFromTitle('***')).toBe('step')
  })

  it('ignores the node being renamed', () => {
    const graph = { edges: [], nodes: [node({ id: 'a', key: 'wait' })] }
    expect(uniqueKey(graph, 'wait', 'a')).toBe('wait')
    expect(uniqueKey(graph, 'wait')).toBe('wait_2')
  })

  it('gives a duplicate its own key and id', () => {
    const graph = { edges: [], nodes: [node({ id: 'a', title: 'Settle' })] }
    const { node: copy } = duplicateNode(graph, 'a')
    expect(copy?.id).not.toBe('a')
    expect(copy?.title).toBe('Settle copy')
    expect(copy?.key).toBe('settle_copy')
  })
})

describe('connections', () => {
  const graph: WorkflowGraph = {
    edges: [{ port: 0, source: 'w', target: 'd' }],
    nodes: [
      node({ id: 't', type: 'manual' }),
      node({ id: 'w' }),
      node({ id: 'd', type: 'deploy' }),
    ],
  }

  it('refuses edges into a trigger, into the source, and duplicates', () => {
    expect(
      canConnect(graph, TYPES, { port: 0, source: 'w', target: 't' }),
    ).toBe(false)
    expect(
      canConnect(graph, TYPES, { port: 0, source: 'w', target: 'w' }),
    ).toBe(false)
    expect(
      canConnect(graph, TYPES, { port: 0, source: 'w', target: 'd' }),
    ).toBe(false)
    expect(
      canConnect(graph, TYPES, { port: 0, source: 't', target: 'w' }),
    ).toBe(true)
  })

  it('connects a new node to the output it was dropped from', () => {
    const n = createNode(graph, wait, { x: 0, y: 0 })
    const next = insertNode(graph, n, TYPES, { port: 1, source: 'd' })
    expect(next.edges).toContainEqual({ port: 1, source: 'd', target: n.id })
  })

  it('does not connect into a new trigger', () => {
    const n = createNode(graph, manual, { x: 0, y: 0 })
    expect(
      insertNode(graph, n, TYPES, { port: 0, source: 'w' }).edges,
    ).toHaveLength(1)
  })

  it('removes the edges of a deleted node', () => {
    const next = removeNode(graph, 'w')
    expect(next.nodes.map((n) => n.id)).toEqual(['t', 'd'])
    expect(next.edges).toEqual([])
  })
})

describe('replacePorts', () => {
  const graph: WorkflowGraph = {
    edges: [
      { port: 0, source: 'm', target: 'a' },
      { port: 1, source: 'm', target: 'b' },
      { port: 2, source: 'm', target: 'c' },
      { port: 1, source: 'x', target: 'c' },
    ],
    nodes: [
      node({ id: 'm', params: { branches: ['A', 'B', 'C'] } }),
      node({ id: 'x', params: { branches: ['A', 'B'] } }),
    ],
  }

  it('sets the params of the node', () => {
    const next = replacePorts(graph, 'm', { branches: ['C'] }, [0, 1, 2])
    expect(next.nodes.map((saved) => saved.params)).toEqual([
      { branches: ['C'] },
      { branches: ['A', 'B'] },
    ])
  })

  it('moves the edges of the node to their new ports', () => {
    const next = replacePorts(graph, 'm', {}, [2, 0, 1])
    expect(next.edges).toEqual([
      { port: 2, source: 'm', target: 'a' },
      { port: 0, source: 'm', target: 'b' },
      { port: 1, source: 'm', target: 'c' },
      { port: 1, source: 'x', target: 'c' },
    ])
  })

  it('drops the edges of a port mapped to null', () => {
    const next = replacePorts(graph, 'm', {}, [0, null, 2])
    expect(next.edges).toEqual([
      { port: 0, source: 'm', target: 'a' },
      { port: 2, source: 'm', target: 'c' },
      { port: 1, source: 'x', target: 'c' },
    ])
  })

  it('drops the edges of a port the mapping does not reach', () => {
    const next = replacePorts(graph, 'm', {}, [0, 1])
    expect(next.edges).toEqual([
      { port: 0, source: 'm', target: 'a' },
      { port: 1, source: 'm', target: 'b' },
      { port: 1, source: 'x', target: 'c' },
    ])
  })

  it('leaves the edges of other nodes alone', () => {
    const next = replacePorts(graph, 'm', {}, [null, null, null])
    expect(next.edges).toEqual([{ port: 1, source: 'x', target: 'c' }])
  })
})

describe('currentIssues', () => {
  it('drops the issues of connections that changed', () => {
    const issue = { code: 'x', message: 'x', severity: 'error' as const }
    const issues = [
      { ...issue, edge_index: 0, node_id: null },
      { ...issue, edge_index: null, node_id: 'a' },
      { ...issue, edge_index: null, node_id: null },
    ]
    const graph: WorkflowGraph = {
      edges: [{ port: 0, source: 'a', target: 'b' }],
      nodes: [node({ id: 'a' }), node({ id: 'b' })],
    }
    const validated = { edges: graph.edges, issues }
    const renamed = updateNode(graph, 'a', { title: 'New' })
    expect(currentIssues(renamed, validated)).toEqual(issues)
    expect(currentIssues(removeNode(graph, 'b'), validated)).toEqual(
      issues.slice(1),
    )
  })
})

describe('insertNode', () => {
  const graph: WorkflowGraph = {
    edges: [{ port: 1, source: 'd', target: 'w' }],
    nodes: [node({ id: 'd', type: 'deploy' }), node({ id: 'w' })],
  }
  const added = node({ id: 'new' })

  it('goes into a connection and keeps what comes after it', () => {
    const after = { edgeIndex: 0, port: 1, source: 'd' }
    expect(insertNode(graph, added, TYPES, after).edges).toEqual([
      { port: 1, source: 'd', target: 'new' },
      { port: 0, source: 'new', target: 'w' },
    ])
  })

  it('goes after an output that leads nowhere', () => {
    const after = { port: 0, source: 'd' }
    expect(insertNode(graph, added, TYPES, after).edges).toEqual([
      ...graph.edges,
      { port: 0, source: 'd', target: 'new' },
    ])
  })
})

describe('spliceNode', () => {
  const nodes = ['a', 'b', 'c', 'd'].map((id) => node({ id }))

  it('connects what came before to the one step after', () => {
    const edges = [
      { port: 1, source: 'a', target: 'b' },
      { port: 0, source: 'b', target: 'c' },
    ]
    const next = spliceNode({ edges, nodes }, 'b', TYPES)
    expect(next.edges).toEqual([{ port: 1, source: 'a', target: 'c' }])
    expect(next.nodes.map((n) => n.id)).toEqual(['a', 'c', 'd'])
  })

  it('does not choose between two ways out', () => {
    const edges = [
      { port: 0, source: 'a', target: 'b' },
      { port: 0, source: 'b', target: 'c' },
      { port: 1, source: 'b', target: 'd' },
    ]
    expect(spliceNode({ edges, nodes }, 'b', TYPES).edges).toEqual([])
  })
})

describe('script steps', () => {
  it('start with no inputs and no branches, and have one output', () => {
    const n = createNode({ edges: [], nodes: [] }, SCRIPT, { x: 0, y: 0 })
    expect(n.params).toEqual({ branches: [], inputs: {} })
    expect(portsOf(n, { script: SCRIPT })).toEqual([''])
  })

  it('have one output port per branch', () => {
    const n = node({ params: { branches: ['low', 'high'] }, type: 'script' })
    expect(portsOf(n, { script: SCRIPT })).toEqual(['low', 'high'])
  })
})

describe('condition ports', () => {
  const types = { condition: CONDITION }

  it('are True and False for a node without a mode', () => {
    const condition = node({ params: { conditions: [] }, type: 'condition' })
    expect(portsOf(condition, types)).toEqual(['True', 'False'])
  })

  it('are the case names and No match in case mode', () => {
    const condition = node({
      params: {
        cases: [{ conditions: [], label: 'Red', match: 'all' }],
        mode: 'case',
      },
      type: 'condition',
    })
    expect(portsOf(condition, types)).toEqual(['Red', 'No match'])
  })
})
