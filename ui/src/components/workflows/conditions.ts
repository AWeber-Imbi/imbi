import { isRecord } from '@/lib/json'
import { plural } from '@/lib/plural'

import type { ReferenceGroup } from './references'

export interface Condition {
  a?: unknown
  b?: unknown
  operator: string
}

export interface ConditionCase {
  conditions: Condition[]
  label?: null | string
  match: Match
}

export type ConditionMode = 'boolean' | 'case'

export interface PortChange {
  mapping: (null | number)[]
  params: Record<string, unknown>
}

interface Fit {
  needs: string
  types: string[]
}

type Match = 'all' | 'any'

type Side = 'a' | 'b'

export const MAX_CASES = 20
export const MAX_CONDITIONS = 10
export const MAX_LABEL_LENGTH = 40
export const NO_MATCH = 'No match'

export const OPERATOR_LABELS: Record<string, string> = {
  contains: 'contains',
  ends_with: 'ends with',
  equals: 'equals',
  greater_or_equal: 'is greater than or equal to',
  greater_than: 'is greater than',
  is_empty: 'is empty',
  is_not_empty: 'is not empty',
  less_or_equal: 'is less than or equal to',
  less_than: 'is less than',
  matches: 'matches (regex)',
  not_contains: 'does not contain',
  not_equals: 'does not equal',
  starts_with: 'starts with',
}

const UNARY = new Set(['is_empty', 'is_not_empty'])

const ANY: Fit = {
  needs: 'any value',
  types: ['string', 'integer', 'number', 'boolean', 'array', 'object'],
}
const SCALAR: Fit = {
  needs: 'a single value',
  types: ['string', 'integer', 'number', 'boolean'],
}
const NUMBER: Fit = { needs: 'a number', types: ['integer', 'number'] }
const TEXT: Fit = { needs: 'text', types: ['string'] }
const TEXT_OR_LIST: Fit = {
  needs: 'text or a list',
  types: ['string', 'array'],
}

const FITS: Record<string, [Fit, Fit]> = {
  contains: [TEXT_OR_LIST, SCALAR],
  ends_with: [TEXT, SCALAR],
  equals: [SCALAR, SCALAR],
  greater_or_equal: [NUMBER, NUMBER],
  greater_than: [NUMBER, NUMBER],
  is_empty: [ANY, ANY],
  is_not_empty: [ANY, ANY],
  less_or_equal: [NUMBER, NUMBER],
  less_than: [NUMBER, NUMBER],
  matches: [TEXT, SCALAR],
  not_contains: [TEXT_OR_LIST, SCALAR],
  not_equals: [SCALAR, SCALAR],
  starts_with: [TEXT, SCALAR],
}

const WHOLE_REFERENCE =
  /^\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)\s*\}\}$/

export function conditionWarnings(
  row: Condition,
  groups: ReferenceGroup[],
): string[] {
  const sides: Side[] = isUnary(row.operator) ? ['a'] : ['a', 'b']
  return sides.flatMap((side) => {
    const types = referenceTypes(row[side], groups)
    const needs = mismatch(row.operator, side, types)
    if (!needs) return []
    return [
      `${String(row[side])} is ${types.join(' or ')}, but "${operatorLabel(row.operator)}" needs ${needs}.`,
    ]
  })
}

export function isUnary(operator: string): boolean {
  return UNARY.has(operator)
}

export function mismatch(
  operator: string,
  side: Side,
  types: string[],
): null | string {
  const fit = FITS[operator]?.[side === 'a' ? 0 : 1]
  if (!fit || types.length === 0) return null
  return types.some((type) => fit.types.includes(type)) ? null : fit.needs
}

export function operatorLabel(operator: string): string {
  return OPERATOR_LABELS[operator] ?? operator.replace(/_/g, ' ')
}

export function referenceTypes(
  value: unknown,
  groups: ReferenceGroup[],
): string[] {
  const path =
    typeof value === 'string' ? WHOLE_REFERENCE.exec(value)?.[1] : undefined
  if (!path || path.split('.')[0] === 'trigger') return []
  const reference = groups
    .flatMap((group) => group.references)
    .find((candidate) => candidate.path === path)
  if (!reference) return []
  return reference.type
    .replace(/array<.*?>/g, 'array')
    .split(' | ')
    .filter((type) => type !== 'null' && type !== 'any')
}

const BOOLEAN_PORTS = ['True', 'False']
const LABEL_WHITESPACE = /^[ \t\n\r\f\v]+|[ \t\n\r\f\v]+$/g

export function addCase(params: Record<string, unknown>): PortChange {
  const cases = casesOf(params)
  const added: ConditionCase = {
    conditions: [seedCondition(cases[cases.length - 1]?.conditions)],
    match: 'all',
  }
  return {
    mapping: [...cases.map((_, index) => index), cases.length + 1],
    params: { ...params, cases: [...cases, added] },
  }
}

export function caseName(conditionCase: ConditionCase, index: number): string {
  return trimmedLabel(conditionCase.label) || `Case ${index + 1}`
}

export function casesOf(params: Record<string, unknown>): ConditionCase[] {
  if (!Array.isArray(params.cases)) return []
  return params.cases.map((item: unknown) =>
    isRecord(item)
      ? (item as unknown as ConditionCase)
      : { conditions: [], match: 'all' },
  )
}

export function conditionMode(params: Record<string, unknown>): ConditionMode {
  return params.mode === 'case' ? 'case' : 'boolean'
}

export function conditionPorts(params: Record<string, unknown>): string[] {
  if (conditionMode(params) === 'boolean') return [...BOOLEAN_PORTS]
  return [...caseNames(casesOf(params)), NO_MATCH]
}

export function duplicateCaseNames(cases: ConditionCase[]): Set<number> {
  const names = caseNames(cases)
  return new Set(
    names.flatMap((name, index) =>
      name === NO_MATCH || names.indexOf(name) !== names.lastIndexOf(name)
        ? [index]
        : [],
    ),
  )
}

export function listed(items: string[]): string {
  if (items.length < 2) return items.join('')
  return `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`
}

export function matchOf(value: unknown): Match {
  return value === 'any' ? 'any' : 'all'
}

export function moveCase(
  params: Record<string, unknown>,
  from: number,
  to: number,
): PortChange {
  const cases = casesOf(params)
  const order = cases.map((_, index) => index)
  order.splice(to, 0, ...order.splice(from, 1))
  return {
    mapping: [...cases.map((_, index) => order.indexOf(index)), cases.length],
    params: { ...params, cases: order.map((index) => cases[index]) },
  }
}

/**
 * What removing `conditionCase` loses: its label, its filled-in
 * conditions and its `connections` outgoing edges. Empty when nothing
 * is lost.
 */
export function removalLosses(
  conditionCase: ConditionCase,
  connections: number,
): string {
  const conditions = Array.isArray(conditionCase.conditions)
    ? conditionCase.conditions.filter(isFilled).length
    : 0
  const label = trimmedLabel(conditionCase.label)
  return listed([
    ...(label ? [`the label ${label}`] : []),
    ...(conditions > 0
      ? [plural(conditions, { one: '# condition', other: '# conditions' })]
      : []),
    ...(connections > 0
      ? [plural(connections, { one: '# connection', other: '# connections' })]
      : []),
  ])
}

/** Where each of `count` ports goes when port `index` is removed. */
export function removalMapping(
  count: number,
  index: number,
): (null | number)[] {
  return Array.from({ length: count }, (_, port) =>
    port === index ? null : port - Number(port > index),
  )
}

export function removeCase(
  params: Record<string, unknown>,
  index: number,
): PortChange {
  const cases = casesOf(params)
  return {
    mapping: removalMapping(cases.length + 1, index),
    params: {
      ...params,
      cases: cases.filter((_, position) => position !== index),
    },
  }
}

export function switchMode(
  params: Record<string, unknown>,
  mode: ConditionMode,
): PortChange & { droppedCases: number; droppedLabel: string } {
  if (conditionMode(params) === mode) {
    return {
      droppedCases: 0,
      droppedLabel: '',
      mapping: conditionPorts(params).map((_, port) => port),
      params,
    }
  }
  if (mode === 'case') {
    const first: ConditionCase = {
      conditions: conditionsOrSeed(params.conditions),
      match: matchOf(params.match),
    }
    return {
      droppedCases: 0,
      droppedLabel: '',
      mapping: [0, 1],
      params: {
        ...without(params, 'conditions', 'match'),
        cases: [first],
        mode,
      },
    }
  }
  const cases = casesOf(params)
  return {
    droppedCases: Math.max(0, cases.length - 1),
    droppedLabel: trimmedLabel(cases[0]?.label),
    mapping: [...cases.map((_, index) => (index === 0 ? 0 : null)), 1],
    params: {
      ...without(params, 'cases'),
      conditions: conditionsOrSeed(cases[0]?.conditions),
      match: matchOf(cases[0]?.match),
      mode,
    },
  }
}

function caseNames(cases: ConditionCase[]): string[] {
  return cases.map((conditionCase, index) => caseName(conditionCase, index))
}

function conditionsOrSeed(conditions: unknown): Condition[] {
  return Array.isArray(conditions) && conditions.length > 0
    ? (conditions as Condition[])
    : [seedCondition()]
}

function isFilled(condition: unknown): boolean {
  return (
    isRecord(condition) &&
    [condition.a, condition.b].some(
      (value) => value !== undefined && value !== null && value !== '',
    )
  )
}

function seedCondition(conditions?: unknown): Condition {
  const source = Array.isArray(conditions) ? (conditions[0] as unknown) : null
  if (!isRecord(source) || typeof source.operator !== 'string') {
    return { a: '', b: '', operator: 'equals' }
  }
  const operator = source.operator
  return isUnary(operator)
    ? { a: source.a, operator }
    : { a: source.a, b: '', operator }
}

function trimmedLabel(label: unknown): string {
  return typeof label === 'string' ? label.replace(LABEL_WHITESPACE, '') : ''
}

function without(
  params: Record<string, unknown>,
  ...names: string[]
): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(params).filter(([name]) => !names.includes(name)),
  )
}
