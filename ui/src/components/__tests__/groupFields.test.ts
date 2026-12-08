import { describe, expect, it } from 'vitest'

import { groupFields } from '../ProjectAttributesSection'

const field = (key: string, group?: string, order?: number) => ({
  def: { 'x-ui': { group, order } },
  key,
  label: key,
  rawValue: null,
  value: null,
})

const GROUPS = [
  { label: 'Ownership', slug: 'ownership' },
  { label: 'Build', slug: 'build' },
  { label: 'Runtime', slug: 'runtime' },
]

describe('groupFields', () => {
  it('renders groups in org order, by order then A to Z, Other last', () => {
    const out = groupFields(
      [
        field('zeta', 'build'),
        field('alpha', 'build'),
        field('first', 'build', 1),
        field('lang', 'runtime'),
        field('stray', 'deleted-group'),
        field('loose'),
      ],
      GROUPS,
    )
    expect(out.map(([label, list]) => [label, list.map((f) => f.key)])).toEqual(
      [
        ['Build', ['first', 'alpha', 'zeta']],
        ['Runtime', ['lang']],
        ['Other', ['loose', 'stray']],
      ],
    )
  })

  it('drops empty groups, except the one to keep', () => {
    const out = groupFields([field('lang', 'runtime')], GROUPS)
    expect(out.map(([label]) => label)).toEqual(['Runtime'])
    const kept = groupFields([field('lang', 'runtime')], GROUPS, 'build')
    expect(kept.map(([label]) => label)).toEqual(['Build', 'Runtime'])
  })
})
