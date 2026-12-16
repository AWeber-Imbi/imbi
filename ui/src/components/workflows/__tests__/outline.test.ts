import { describe, expect, it } from 'vitest'

import { spliceNode } from '../graph'
import { BOX_H, BOX_W, longBranches, mapLayout } from '../mapLayout'
import {
  buildOutline,
  connectTargets,
  firstLink,
  type Item,
  keysTo,
  stepPath,
  stepsOf,
  suggestedTypes,
} from '../outline'
import type { WorkflowGraph } from '../types'
import { node, TYPES } from './fixtures'

const edge = (source: string, target: string, port = 0) => ({
  port,
  source,
  target,
})

/**
 * Two triggers start `read`, then `ship` (Succeeded to `check`, Failed
 * to `undo` and `tell`). A third trigger starts `late`, which continues
 * at `read`. Nothing leads to `lost`.
 */
const GRAPH: WorkflowGraph = {
  edges: [
    edge('t1', 'read'),
    edge('t2', 'read'),
    edge('t3', 'late'),
    edge('late', 'read'),
    edge('read', 'ship'),
    edge('ship', 'undo', 1),
    edge('undo', 'tell'),
    edge('ship', 'check', 0),
  ],
  nodes: [
    ...['t1', 't2', 't3'].map((id) =>
      node({ id, key: id, title: id, type: 'manual' }),
    ),
    ...['read', 'late', 'undo', 'tell', 'check', 'lost'].map((id) =>
      node({ id, key: id, title: id }),
    ),
    node({ id: 'ship', key: 'ship', title: 'ship', type: 'deploy' }),
  ],
}

const ids = (items: Item[]) => items.map((i) => `${i.kind}:${i.node.id}`)

describe('buildOutline', () => {
  const flows = buildOutline(GRAPH, TYPES)

  it('gives one flow per step that triggers start', () => {
    expect(
      flows.map((f) => [f.title, f.triggers.map((t) => t.id), ids(f.items)]),
    ).toEqual([
      ['Main flow', ['t1', 't2'], ['step:read', 'step:ship']],
      ['Flow 2', ['t3'], ['step:late', 'link:read']],
      ['Not connected', [], ['step:lost']],
    ])
  })

  it('puts the wired outputs below their step, in port order', () => {
    const ship = flows[0].items[1]
    expect(
      ship.kind === 'step' && ship.branches.map((b) => [b.label, ids(b.items)]),
    ).toEqual([
      ['Succeeded', ['step:check']],
      ['Failed', ['step:undo', 'step:tell']],
    ])
  })

  it('shows every step once, also on a cycle', () => {
    const graph: WorkflowGraph = {
      edges: [edge('a', 'b'), edge('b', 'a')],
      nodes: [node({ id: 'a' }), node({ id: 'b' })],
    }
    expect(buildOutline(graph, TYPES).map((f) => ids(f.items))).toEqual([
      ['step:a', 'step:b', 'link:a'],
    ])
    const all = flows.flatMap((f) => stepsOf(f.items)).map((n) => n.id)
    expect(new Set(all).size).toBe(all.length)
    expect(all).toHaveLength(7)
  })

  it('keeps a trigger that starts nothing', () => {
    const graph = { edges: [], nodes: [node({ id: 't', type: 'manual' })] }
    expect(buildOutline(graph, TYPES)).toMatchObject([
      { id: 't', items: [], triggers: [{ id: 't' }] },
    ])
  })

  it('finds where a collapsed flow continues and what holds a step', () => {
    expect(firstLink(flows[1].items)?.id).toBe('read')
    expect(keysTo(flows, 'tell')).toEqual(['read', 'ship:1:undo'])
    expect(keysTo(flows, 't1')).toEqual([])
  })
})

describe('connectTargets', () => {
  it('offers no trigger, no earlier step, and no step twice', () => {
    expect(connectTargets(GRAPH, TYPES, 'ship', 0).map((n) => n.id)).toEqual([
      'undo',
      'tell',
      'lost',
    ])
  })
})

describe('mapLayout', () => {
  const flows = buildOutline(GRAPH, TYPES)

  it('puts no box over another', () => {
    const { boxes } = mapLayout(flows, new Set())
    expect(boxes).toHaveLength(11)
    for (const a of boxes) {
      for (const b of boxes) {
        if (a === b) continue
        expect(
          Math.abs(a.x - b.x) >= BOX_W || Math.abs(a.y - b.y) >= BOX_H,
        ).toBe(true)
      }
    }
  })

  it('continues the longest branch down and puts the other right', () => {
    const { boxes } = mapLayout(flows, new Set())
    const at = (id: string) => boxes.find((b) => b.node.id === id)!
    expect(at('undo').x).toBe(at('ship').x)
    expect(at('undo').y).toBeGreaterThan(at('ship').y)
    expect(at('check').y).toBe(at('ship').y)
    expect(at('check').x).toBeGreaterThan(at('ship').x)
  })

  it('draws no line between steps that are not connected', () => {
    const nodes = ['a', 'b', 'c'].map((id) => node({ id }))
    const layout = mapLayout(
      buildOutline({ edges: [edge('b', 'c')], nodes }, TYPES),
      new Set(),
    )
    expect(layout.edges.map((e) => e.key)).toEqual(['b>c'])
  })

  it('keeps the key of a box when a step before it goes away', () => {
    const keys = (graph: WorkflowGraph) =>
      mapLayout(buildOutline(graph, TYPES), new Set()).boxes.map((b) => b.key)
    const all = keys(GRAPH)
    expect(new Set(all).size).toBe(all.length)
    expect(all).toContain('tell')
    expect(keys(spliceNode(GRAPH, 'undo', TYPES))).toEqual(
      expect.arrayContaining(['ship', 'tell', 'check', 'link/late']),
    )
  })

  it('draws a collapsed branch as one group', () => {
    const { boxes } = mapLayout(flows, new Set(['ship:1:undo']))
    expect(boxes.filter((b) => b.kind === 'group')).toHaveLength(1)
    expect(boxes.some((b) => b.node.id === 'tell')).toBe(false)
    expect(longBranches(flows)).toEqual([])
  })
})

describe('the Add step dialog', () => {
  it('names the output that the new step follows', () => {
    expect(stepPath(GRAPH, TYPES, { port: 0, source: 'undo' })).toBe(
      'ship › Failed › undo',
    )
    expect(stepPath(GRAPH, TYPES, { port: 1, source: 'ship' })).toBe(
      'ship › Failed',
    )
  })

  it('suggests the types that follow the type of the step', () => {
    expect(suggestedTypes(GRAPH, TYPES, 'lost').map((t) => t.type)).toEqual([
      'wait',
      'deploy',
    ])
    expect(suggestedTypes(GRAPH, TYPES, 'nope')).toEqual([])
  })
})
