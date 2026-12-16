import { conditionPorts } from './conditions'
import type {
  JsonSchema,
  StepType,
  ValidationIssue,
  WorkflowEdge,
  WorkflowGraph,
  WorkflowNode,
} from './types'

// Pure graph changes for the workflow editor. Components hold the
// state; these functions compute every change, so tests can cover them
// without a DOM.

interface Point {
  x: number
  y: number
}

export const KEY_PATTERN = /^[a-z][a-z0-9_]*$/
/** A new node's branches when its type takes ports from `params.branches`. */
const DEFAULT_BRANCHES = ['Yes', 'No']

export type StepTypes = Record<string, StepType>

export function canConnect(
  graph: WorkflowGraph,
  types: StepTypes,
  edge: WorkflowEdge,
): boolean {
  const target = graph.nodes.find((n) => n.id === edge.target)
  if (!target || edge.source === edge.target) return false
  if (types[target.type]?.trigger) return false
  return !graph.edges.some(
    (e) =>
      e.source === edge.source &&
      e.port === edge.port &&
      e.target === edge.target,
  )
}

export function connect(
  graph: WorkflowGraph,
  types: StepTypes,
  edge: WorkflowEdge,
): WorkflowGraph {
  if (!canConnect(graph, types, edge)) return graph
  return { ...graph, edges: [...graph.edges, edge] }
}

export function createNode(
  graph: WorkflowGraph,
  type: StepType,
  position: Point,
): WorkflowNode {
  const params = defaultParams(type.params_schema)
  if (type.ports === null && !Array.isArray(params.branches)) {
    params.branches = [...DEFAULT_BRANCHES]
  }
  return {
    id: crypto.randomUUID(),
    join: 'any',
    key: uniqueKey(graph, keyFromTitle(type.label)),
    params,
    position,
    title: type.label,
    type: type.type,
  }
}

/** The issues that still fit the graph. An edge index is only correct
 * for the connections that were validated. */
export function currentIssues(
  graph: WorkflowGraph,
  validated: { edges: WorkflowEdge[]; issues: ValidationIssue[] },
): ValidationIssue[] {
  if (validated.edges === graph.edges) return validated.issues
  return validated.issues.filter((i) => i.node_id || i.edge_index == null)
}

export function duplicateNode(
  graph: WorkflowGraph,
  id: string,
): { graph: WorkflowGraph; node: null | WorkflowNode } {
  const source = graph.nodes.find((n) => n.id === id)
  if (!source) return { graph, node: null }
  const title = `${source.title} copy`
  const node: WorkflowNode = {
    ...structuredClone(source),
    id: crypto.randomUUID(),
    key: uniqueKey(graph, keyFromTitle(title)),
    position: { x: source.position.x + 40, y: source.position.y + 120 },
    title,
  }
  return { graph: { ...graph, nodes: [...graph.nodes, node] }, node }
}

/**
 * Add `node`, after an output when `after` is set. With `edgeIndex`,
 * the node goes into that connection: its first output continues at the
 * old target.
 */
export function insertNode(
  graph: WorkflowGraph,
  node: WorkflowNode,
  types: StepTypes,
  after?: { edgeIndex?: number; port: number; source: string },
): WorkflowGraph {
  const added = { ...graph, nodes: [...graph.nodes, node] }
  if (!after) return added
  const { edgeIndex, port, source } = after
  const edge = { port, source, target: node.id }
  const old = edgeIndex === undefined ? undefined : graph.edges[edgeIndex]
  if (!old) return connect(added, types, edge)
  const open = { ...added, edges: graph.edges.filter((e) => e !== old) }
  return connect(connect(open, types, edge), types, {
    port: 0,
    source: node.id,
    target: old.target,
  })
}

export function isSinglePort(ports: string[]): boolean {
  return ports.length === 1 && ports[0] === ''
}

/** The step that shows an issue. An issue of a connection shows on the
 * step that it leaves. */
export function issueNode(
  graph: WorkflowGraph,
  issue: ValidationIssue,
): null | string {
  if (issue.node_id) return issue.node_id
  if (issue.edge_index == null) return null
  return graph.edges[issue.edge_index]?.source ?? null
}

/** A node key from a title: lower case, `_` separators, starts with a letter. */
export function keyFromTitle(title: string): string {
  const slug = title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
  if (!slug) return 'step'
  return /^[a-z]/.test(slug) ? slug : `step_${slug}`
}

/** The output port labels of a node. `[""]` is one unnamed port, also
 * for a type with ports from `params.branches` and no branches. */
export function portsOf(node: WorkflowNode, types: StepTypes): string[] {
  if (node.type === 'condition') return conditionPorts(node.params)
  const type = types[node.type]
  if (!type) return ['']
  if (type.ports !== null) return type.ports
  const branches = node.params.branches
  const ports = Array.isArray(branches) ? branches.map(String) : []
  return ports.length > 0 ? ports : ['']
}

export function removeEdge(graph: WorkflowGraph, index: number): WorkflowGraph {
  return { ...graph, edges: graph.edges.filter((_, i) => i !== index) }
}

/** Remove a node and every edge into or out of it. */
export function removeNode(graph: WorkflowGraph, id: string): WorkflowGraph {
  return {
    edges: graph.edges.filter((e) => e.source !== id && e.target !== id),
    nodes: graph.nodes.filter((n) => n.id !== id),
  }
}

/** Set a node's params and move its edges: `mapping[port]` is the new
 * port; `null`, or no entry, drops the edges. */
export function replacePorts(
  graph: WorkflowGraph,
  nodeId: string,
  params: Record<string, unknown>,
  mapping: (null | number)[],
): WorkflowGraph {
  return {
    ...graph,
    edges: graph.edges.flatMap((edge) => {
      if (edge.source !== nodeId) return [edge]
      const port = mapping[edge.port]
      return typeof port === 'number' ? [{ ...edge, port }] : []
    }),
    nodes: graph.nodes.map((node) =>
      node.id === nodeId ? { ...node, params } : node,
    ),
  }
}

/** Remove a node. When it has one way out, what came before it
 * continues there, so the steps after it stay connected. */
export function spliceNode(
  graph: WorkflowGraph,
  id: string,
  types: StepTypes,
): WorkflowGraph {
  const before = graph.edges.filter((e) => e.target === id)
  const after = graph.edges.filter((e) => e.source === id)
  const next = removeNode(graph, id)
  if (after.length !== 1) return next
  return before.reduce(
    (g, e) => connect(g, types, { ...e, target: after[0].target }),
    next,
  )
}

/** `base`, or `base_2`, `base_3`, … when another node has the key. */
export function uniqueKey(
  graph: WorkflowGraph,
  base: string,
  exceptId?: string,
): string {
  const taken = new Set(
    graph.nodes.filter((n) => n.id !== exceptId).map((n) => n.key),
  )
  if (!taken.has(base)) return base
  let i = 2
  while (taken.has(`${base}_${i}`)) i++
  return `${base}_${i}`
}

export function updateNode(
  graph: WorkflowGraph,
  id: string,
  patch: Partial<WorkflowNode>,
): WorkflowGraph {
  return {
    ...graph,
    nodes: graph.nodes.map((n) => (n.id === id ? { ...n, ...patch } : n)),
  }
}

function defaultParams(schema: JsonSchema): Record<string, unknown> {
  const params: Record<string, unknown> = {}
  for (const [name, prop] of Object.entries(schema.properties ?? {})) {
    if (prop.default !== undefined) params[name] = structuredClone(prop.default)
  }
  return params
}
