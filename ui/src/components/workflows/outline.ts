import { canConnect, isSinglePort, portsOf, type StepTypes } from './graph'
import { ancestorDistances } from './references'
import type { StepType, WorkflowGraph, WorkflowNode } from './types'

// The workflow graph as a tree, which the outline and the map draw. A
// step has one place in the tree: every other path to it is a link.

export interface Branch {
  items: Item[]
  /** Names the connection, also as the key of its collapsed state. */
  key: string
  label: string
  port: number
}

export interface Flow {
  id: string
  items: Item[]
  title: string
  triggers: WorkflowNode[]
}

export type Item =
  | {
      branches: Branch[]
      kind: 'step'
      node: WorkflowNode
      /** Nothing connects the item before it to this step. */
      starts?: boolean
    }
  | { kind: 'link'; node: WorkflowNode }

/** What a row says about a step, from its params and its issues. */
export interface NodeSummary {
  agent?: string
  text: string
  tone: 'danger' | 'normal' | 'warning'
}

/**
 * One flow for each step that a trigger starts, one for each trigger
 * that starts nothing, and one for the steps that no trigger reaches.
 */
export function buildOutline(graph: WorkflowGraph, types: StepTypes): Flow[] {
  const byId = new Map(graph.nodes.map((n) => [n.id, n]))
  const outgoing = (id: string) =>
    graph.edges
      .filter((e) => e.source === id && byId.has(e.target))
      .sort((a, b) => a.port - b.port)
  const visited = new Set<string>()

  const walk = (start: string): Item[] => {
    const items: Item[] = []
    let next: string | undefined = start
    while (next !== undefined) {
      const node: WorkflowNode = byId.get(next)!
      if (visited.has(next)) {
        items.push({ kind: 'link', node })
        break
      }
      visited.add(next)
      const ports = portsOf(node, types)
      const edges = outgoing(next)
      // One unnamed output continues at the same level.
      if (isSinglePort(ports) && edges.length <= 1) {
        items.push({ branches: [], kind: 'step', node })
        next = edges[0]?.target
        continue
      }
      items.push({
        branches: edges.map((e) => ({
          items: walk(e.target),
          key: `${e.source}:${e.port}:${e.target}`,
          label: ports[e.port] || 'Then',
          port: e.port,
        })),
        kind: 'step',
        node,
      })
      break
    }
    return items
  }

  const isTrigger = (n: WorkflowNode) => !!types[n.type]?.trigger
  const flows: Flow[] = []
  const byTarget = new Map<string, Flow>()
  for (const trigger of graph.nodes.filter(isTrigger)) {
    visited.add(trigger.id)
    const targets = outgoing(trigger.id).map((e) => e.target)
    for (const id of targets.length > 0 ? targets : [trigger.id]) {
      const flow = byTarget.get(id)
      if (flow) {
        flow.triggers.push(trigger)
        continue
      }
      const added: Flow = {
        id,
        items: [],
        title: flows.length === 0 ? 'Main flow' : `Flow ${flows.length + 1}`,
        triggers: [trigger],
      }
      byTarget.set(id, added)
      flows.push(added)
      if (id !== trigger.id) added.items = walk(id)
    }
  }

  // Start at the steps with nothing before them, then take what is left:
  // a cycle has no start.
  const left = () => graph.nodes.filter((n) => !visited.has(n.id))
  const roots = left().filter(
    (n) => !graph.edges.some((e) => e.target === n.id),
  )
  const walkLoose = (id: string): Item[] =>
    walk(id).map((item, i) =>
      i === 0 && item.kind === 'step' ? { ...item, starts: true } : item,
    )
  const loose = roots.flatMap((n) => walkLoose(n.id))
  for (let rest = left(); rest.length > 0; rest = left()) {
    loose.push(...walkLoose(rest[0].id))
  }
  if (loose.length > 0) {
    flows.push({
      id: 'not-connected',
      items: loose,
      title: 'Not connected',
      triggers: [],
    })
  }
  return flows
}

/** The steps that output `port` of step `id` can go to with no cycle. */
export function connectTargets(
  graph: WorkflowGraph,
  types: StepTypes,
  id: string,
  port: number,
): WorkflowNode[] {
  const before = ancestorDistances(graph, id)
  return graph.nodes.filter(
    (n) =>
      !before.has(n.id) &&
      canConnect(graph, types, { port, source: id, target: n.id }),
  )
}

/** The first link of the items: where a collapsed run continues. */
export function firstLink(items: Item[]): undefined | WorkflowNode {
  for (const item of items) {
    if (item.kind === 'link') return item.node
    for (const branch of item.branches) {
      const link = firstLink(branch.items)
      if (link) return link
    }
  }
  return undefined
}

/** The keys of the flow and the branches that hold a step. */
export function keysTo(flows: Flow[], id: string): string[] {
  const find = (items: Item[]): null | string[] => {
    for (const item of items) {
      if (item.kind === 'link') continue
      if (item.node.id === id) return []
      for (const branch of item.branches) {
        const keys = find(branch.items)
        if (keys) return [branch.key, ...keys]
      }
    }
    return null
  }
  for (const flow of flows) {
    const keys = find(flow.items)
    if (keys) return [flow.id, ...keys]
  }
  return []
}

/** The output that a new step follows, with the branch that leads to
 * its step: `Design? › No › Result to the owner`. */
export function stepPath(
  graph: WorkflowGraph,
  types: StepTypes,
  { port, source }: { port: number; source: string },
): string {
  const node = graph.nodes.find((n) => n.id === source)
  if (!node) return ''
  const parts = [node.title]
  const ports = portsOf(node, types)
  if (!isSinglePort(ports) && ports[port]) parts.push(ports[port])
  const into = graph.edges.find((e) => e.target === source)
  const parent = graph.nodes.find((n) => n.id === into?.source)
  const label = parent && portsOf(parent, types)[into!.port]
  if (parent && label) parts.unshift(parent.title, label)
  return parts.join(' › ')
}

/** The steps of the items, without the links. */
export function stepsOf(items: Item[]): WorkflowNode[] {
  return items.flatMap((item) =>
    item.kind === 'link'
      ? []
      : [item.node, ...item.branches.flatMap((b) => stepsOf(b.items))],
  )
}

/** `Agent · Analysis` for an agent step, else the label of its type. */
export function stepTypeLabel(
  node: WorkflowNode,
  types: StepTypes,
  summary: NodeSummary | undefined,
): string {
  if (summary?.agent) return `Agent · ${summary.agent}`
  return types[node.type]?.label ?? `Unknown type: ${node.type}`
}

/** The types of the steps that follow a step of the same type as
 * `source` in this workflow, most used first. */
export function suggestedTypes(
  graph: WorkflowGraph,
  types: StepTypes,
  source: string,
): StepType[] {
  const typeOf = new Map(graph.nodes.map((n) => [n.id, n.type]))
  const counts = new Map<string, number>()
  for (const edge of graph.edges) {
    const next = typeOf.get(edge.target)
    if (!next || typeOf.get(edge.source) !== typeOf.get(source)) continue
    counts.set(next, (counts.get(next) ?? 0) + 1)
  }
  return [...counts]
    .sort((a, b) => b[1] - a[1])
    .flatMap(([type]) => types[type] ?? [])
}
