import { describe, expect, it } from 'vitest'

import { isInlinePlural, type NodeLike } from './oxlint-plugin-plural'

const id = (name: string): NodeLike => ({ type: 'Identifier', value: name })
const num = (value: number): NodeLike => ({ type: 'Literal', value })
const str = (value: string): NodeLike => ({ type: 'Literal', value })
const tpl = (): NodeLike => ({ type: 'TemplateLiteral' })
const cmp = (operator: string, left: NodeLike, right: NodeLike): NodeLike => ({
  left,
  operator,
  right,
  type: 'BinaryExpression',
})

describe('isInlinePlural', () => {
  it('flags a suffix picked by n === 1', () => {
    expect(isInlinePlural(cmp('===', id('n'), num(1)), str(''), str('s'))).toBe(
      true,
    )
  })

  it('flags whole words picked by n !== 1', () => {
    expect(
      isInlinePlural(cmp('!==', id('n'), num(1)), str('items'), str('item')),
    ).toBe(true)
  })

  it('flags n > 1 and 1 === n', () => {
    expect(isInlinePlural(cmp('>', id('n'), num(1)), str('s'), str(''))).toBe(
      true,
    )
    expect(
      isInlinePlural(cmp('===', num(1), id('n')), str('is'), str('are')),
    ).toBe(true)
  })

  it('flags template literal branches', () => {
    expect(
      isInlinePlural(cmp('===', id('n'), num(1)), str('1 step'), tpl()),
    ).toBe(true)
  })

  it('ignores comparisons with other numbers', () => {
    expect(isInlinePlural(cmp('===', id('n'), num(0)), str(''), str('s'))).toBe(
      false,
    )
    expect(
      isInlinePlural(cmp('===', id('h'), num(24)), str('day'), str('days')),
    ).toBe(false)
  })

  it('ignores operators that do not split one from many', () => {
    expect(isInlinePlural(cmp('<', id('n'), num(1)), str(''), str('s'))).toBe(
      false,
    )
  })

  it('ignores branches that are not strings', () => {
    expect(isInlinePlural(cmp('===', id('n'), num(1)), num(1), num(2))).toBe(
      false,
    )
    expect(
      isInlinePlural(cmp('===', id('n'), num(1)), id('one'), str('many')),
    ).toBe(false)
  })

  it('ignores tests that are not comparisons', () => {
    expect(isInlinePlural(id('one'), str(''), str('s'))).toBe(false)
  })
})
