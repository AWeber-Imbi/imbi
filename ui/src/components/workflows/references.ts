import { isRecord } from '@/lib/json'

import { KEY_PATTERN, type StepTypes } from './graph'
import { type OutputField, typeLabel } from './outputFields'
import type { JsonSchema, WorkflowGraph, WorkflowNode } from './types'

export interface Reference {
  path: string
  type: string
}

export interface ReferenceGroup {
  key: string
  /** The step is not on every path from a trigger to the node. */
  mayNotRun: boolean
  references: Reference[]
  title: string
}

export function ancestorDistances(
  graph: WorkflowGraph,
  nodeId: string,
): Map<string, number> {
  const distances = new Map<string, number>()
  let frontier = [nodeId]
  for (let distance = 1; frontier.length > 0; distance++) {
    frontier = graph.edges
      .filter(
        (edge) =>
          frontier.includes(edge.target) &&
          edge.source !== nodeId &&
          !distances.has(edge.source),
      )
      .map((edge) => edge.source)
    for (const id of frontier) distances.set(id, distance)
  }
  return distances
}

export function insertReference(
  value: string,
  path: string,
  selection: [number, number] | null,
): { caret: number; value: string } {
  const text = `{{ ${path} }}`
  const [start, end] = selection ?? [value.length, value.length]
  return {
    caret: start + text.length,
    value: value.slice(0, start) + text + value.slice(end),
  }
}

export function referenceGroups(
  graph: WorkflowGraph,
  types: StepTypes,
  nodeId: string,
): ReferenceGroup[] {
  const distances = ancestorDistances(graph, nodeId)
  const ancestors = graph.nodes.filter((node) => distances.has(node.id))
  const triggers = ancestors.filter((node) => types[node.type]?.trigger)
  const triggerIds = triggers.map((node) => node.id)
  const steps = ancestors
    .filter((node) => !types[node.type]?.trigger)
    .sort(
      (first, second) =>
        (distances.get(first.id) ?? 0) - (distances.get(second.id) ?? 0),
    )
    .map((node) => ({
      key: node.key,
      mayNotRun: reaches(graph, triggerIds, nodeId, node.id),
      references: stepReferences(
        node,
        types[node.type]?.output_schema,
        afterFailure(graph, node, types[node.type]?.ports ?? [], nodeId),
      ),
      title: node.title,
    }))
  if (triggers.length === 0) return steps
  return [
    ...steps,
    {
      key: 'trigger',
      mayNotRun: false,
      references: triggerReferences(triggers, types),
      title: 'Trigger',
    },
  ]
}

/** A value as plain text and templates. A template that is only a
 * reference to a known step reads `Step title › field`. */
export function templateParts(
  value: string,
  groups: ReferenceGroup[],
): { template: boolean; text: string }[] {
  return value
    .split(/(\{\{.*?\}\})/s)
    .filter(Boolean)
    .map((text) => {
      // Text with no closing braces is not a template yet.
      if (!text.startsWith('{{') || !text.endsWith('}}')) {
        return { template: false, text }
      }
      const inner = text.slice(2, -2).trim()
      const [, key, path] = /^([a-z]\w*)((?:\.\w+)+)$/.exec(inner) ?? []
      const group = groups.find((g) => g.key === key)
      return {
        template: true,
        text: group ? `${group.title} › ${path.slice(1)}` : inner,
      }
    })
}

/** How many values of each group the templates in `params` read. */
export function usedGroups(
  params: Record<string, unknown>,
  groups: ReferenceGroup[],
  rawParams: readonly string[] = [],
): { count: number; group: ReferenceGroup }[] {
  const text = JSON.stringify(
    Object.entries(params).filter(([name]) => !rawParams.includes(name)),
  )
  const templates = (text.match(/\{\{.*?\}\}|\{%.*?%\}/gs) ?? []).join(' ')
  return groups.flatMap((group) => {
    // A key can be invalid while a person edits it.
    if (!KEY_PATTERN.test(group.key)) return []
    const paths = templates.match(
      new RegExp(`(?<![\\w.])${group.key}(?:\\.\\w+)+`, 'g'),
    )
    return paths ? [{ count: new Set(paths).size, group }] : []
  })
}

/** One line about a param: its text, or the names of its entries. */
export function valueSummary(
  value: unknown,
  references: ReferenceGroup[],
): string {
  if (typeof value === 'string' && value) {
    return templateParts(value, references)
      .map((part) => part.text)
      .join('')
  }
  if (typeof value === 'number') return String(value)
  const names = Array.isArray(value)
    ? value.map((v) => String(isRecord(v) ? (v.name ?? '') : v)).filter(Boolean)
    : isRecord(value)
      ? Object.keys(value)
      : []
  if (names.length === 0) return 'Not set'
  return names.length > 4
    ? `${names.slice(0, 3).join(', ')} and ${names.length - 3} more`
    : names.join(', ')
}

/** The node is reached through the step's `Failed` port, where an
 * agent step has no result. */
function afterFailure(
  graph: WorkflowGraph,
  step: WorkflowNode,
  ports: string[],
  nodeId: string,
): boolean {
  const port = ports.indexOf('Failed')
  const targets = graph.edges
    .filter((edge) => edge.source === step.id && edge.port === port)
    .map((edge) => edge.target)
  return reaches(graph, targets, nodeId, step.id)
}

/** A manual trigger's payload is its declared inputs. */
function manualInputs(node: WorkflowNode): Reference[] {
  const inputs = node.params.inputs
  if (!Array.isArray(inputs)) return []
  return (inputs as { name: string; type?: string }[]).map((input) => ({
    path: `trigger.${input.name}`,
    type: input.type === 'text' ? 'string' : (input.type ?? 'string'),
  }))
}

function outputFieldsOf(node: WorkflowNode): OutputField[] {
  const fields = node.params.output_fields
  return Array.isArray(fields) ? (fields as OutputField[]) : []
}

function reaches(
  graph: WorkflowGraph,
  from: string[],
  target: string,
  blocked: string,
): boolean {
  const seen = new Set([blocked, ...from])
  const stack = [...from]
  for (let id = stack.pop(); id !== undefined; id = stack.pop()) {
    if (id === target) return true
    for (const edge of graph.edges) {
      if (edge.source === id && !seen.has(edge.target)) {
        seen.add(edge.target)
        stack.push(edge.target)
      }
    }
  }
  return false
}

function resultReferences(
  fields: OutputField[],
  prefix: string,
  nullable: boolean,
): Reference[] {
  return fields.flatMap((field) => {
    const path = `${prefix}.${field.name}`
    return [
      {
        path,
        type: typeLabel(nullable ? { ...field, required: false } : field),
      },
      ...(field.type === 'object'
        ? resultReferences(
            field.fields ?? [],
            path,
            nullable || field.required === false,
          )
        : []),
    ]
  })
}

function schemaReferences(prefix: string, schema?: JsonSchema): Reference[] {
  return Object.entries(schema?.properties ?? {}).map(([name, property]) => ({
    path: `${prefix}.${name}`,
    type: schemaType(property),
  }))
}

function schemaType(schema: JsonSchema): string {
  if (schema.anyOf) return schema.anyOf.map(schemaType).join(' | ')
  if (schema.type === 'array') {
    return `array<${schema.items ? schemaType(schema.items) : 'any'}>`
  }
  return schema.type ?? (schema.$ref ? 'object' : 'any')
}

function stepReferences(
  node: WorkflowNode,
  schema: JsonSchema | undefined,
  failed: boolean,
): Reference[] {
  const fields = outputFieldsOf(node)
  return schemaReferences(node.key, schema).flatMap((reference) =>
    reference.path === `${node.key}.result`
      ? [reference, ...resultReferences(fields, reference.path, failed)]
      : [reference],
  )
}

function triggerReferences(
  triggers: WorkflowNode[],
  types: StepTypes,
): Reference[] {
  const references = triggers.flatMap((node) => [
    ...manualInputs(node),
    ...schemaReferences('trigger', types[node.type]?.output_schema),
  ])
  if (references.length === 0) return [{ path: 'trigger', type: 'object' }]
  return [
    ...new Map(
      references.map((reference) => [reference.path, reference]),
    ).values(),
  ]
}
