import type { Context, ESTree, Visitor } from '@oxlint/plugins'
import { definePlugin, defineRule } from '@oxlint/plugins'

/** Operators that split "one" from "many" when compared with 1. */
const PLURAL_OPERATORS = new Set(['!=', '!==', '<=', '==', '===', '>'])

export interface NodeLike {
  left?: NodeLike
  operator?: string
  right?: NodeLike
  type: string
  value?: unknown
}

/**
 * Whether a conditional reads as a hand-written pluralization:
 * it compares a value with 1 and both branches are strings, as in
 * `n === 1 ? '' : 's'` or `n > 1 ? 'tickets' : 'ticket'`.
 */
export function isInlinePlural(
  test: NodeLike,
  consequent: NodeLike,
  alternate: NodeLike,
): boolean {
  return (
    test.type === 'BinaryExpression' &&
    PLURAL_OPERATORS.has(test.operator ?? '') &&
    (isOne(test.left) || isOne(test.right)) &&
    isText(consequent) &&
    isText(alternate)
  )
}

function isOne(node: NodeLike | undefined): boolean {
  return node?.type === 'Literal' && node.value === 1
}

function isText(node: NodeLike): boolean {
  return (
    node.type === 'TemplateLiteral' ||
    (node.type === 'Literal' && typeof node.value === 'string')
  )
}

const noInlinePlural = defineRule({
  create(context: Context): Visitor {
    return {
      ConditionalExpression(node: ESTree.ConditionalExpression) {
        if (isInlinePlural(node.test, node.consequent, node.alternate)) {
          context.report({ messageId: 'found', node })
        }
      },
    }
  },
  meta: {
    docs: { description: 'Disallow hand-written pluralization' },
    messages: {
      found:
        "Use plural() from '@/lib/plural', which also formats the count: plural(n, { one: '# item', other: '# items' }).",
    },
    schema: [],
    type: 'suggestion',
  },
})

export default definePlugin({
  meta: { name: 'plural' },
  rules: { 'no-inline-plural': noInlinePlural },
})
