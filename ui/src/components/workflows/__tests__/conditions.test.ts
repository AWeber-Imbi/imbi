import { describe, expect, it } from 'vitest'

import {
  addCase,
  caseName,
  type ConditionCase,
  conditionMode,
  conditionPorts,
  conditionWarnings,
  duplicateCaseNames,
  mismatch,
  moveCase,
  referenceTypes,
  removalMapping,
  removeCase,
  switchMode,
} from '../conditions'
import type { ReferenceGroup } from '../references'

const GROUPS: ReferenceGroup[] = [
  {
    key: 'triage',
    mayNotRun: false,
    references: [
      { path: 'triage.result.count', type: 'integer' },
      { path: 'triage.result.risk', type: 'string | null' },
      { path: 'triage.result.tags', type: 'array<string | null>' },
      { path: 'triage.result', type: 'object | null' },
      { path: 'triage.payload', type: 'any' },
    ],
    title: 'Triage',
  },
  {
    key: 'trigger',
    mayNotRun: false,
    references: [{ path: 'trigger.count', type: 'number' }],
    title: 'Trigger',
  },
]

describe('mismatch', () => {
  it('names what a side needs when no type fits', () => {
    expect(mismatch('greater_than', 'a', ['string'])).toBe('a number')
    expect(mismatch('contains', 'a', ['integer'])).toBe('text or a list')
    expect(mismatch('matches', 'a', ['number'])).toBe('text')
    expect(mismatch('contains', 'b', ['object'])).toBe('a single value')
  })

  it('accepts a fitting or unknown type', () => {
    expect(mismatch('greater_than', 'a', ['integer'])).toBeNull()
    expect(mismatch('contains', 'a', ['array'])).toBeNull()
    expect(mismatch('equals', 'a', ['string', 'array'])).toBeNull()
    expect(mismatch('is_empty', 'a', ['object'])).toBeNull()
    expect(mismatch('greater_than', 'a', [])).toBeNull()
  })
})

describe('referenceTypes', () => {
  it('reads the type of a value that is one reference', () => {
    expect(referenceTypes('{{ triage.result.count }}', GROUPS)).toEqual([
      'integer',
    ])
    expect(referenceTypes('{{triage.result.risk}}', GROUPS)).toEqual(['string'])
    expect(referenceTypes('{{ triage.result.tags }}', GROUPS)).toEqual([
      'array',
    ])
  })

  it('knows no type for text, the trigger, or an untyped value', () => {
    for (const value of [
      'n{{ triage.result.count }}',
      '{{ trigger.count }}',
      '{{ triage.payload }}',
      '{{ triage.result.nope }}',
      5,
      undefined,
    ]) {
      expect(referenceTypes(value, GROUPS)).toEqual([])
    }
  })
})

describe('conditionWarnings', () => {
  it('explains a reference that the operator cannot use', () => {
    expect(
      conditionWarnings(
        { a: '{{ triage.result.risk }}', b: '3', operator: 'greater_than' },
        GROUPS,
      ),
    ).toEqual([
      '{{ triage.result.risk }} is string, but "is greater than" needs a number.',
    ])
    expect(
      conditionWarnings(
        { a: 'x', b: '{{ triage.result }}', operator: 'contains' },
        GROUPS,
      ),
    ).toEqual([
      '{{ triage.result }} is object, but "contains" needs a single value.',
    ])
  })

  it('ignores b of an empty check', () => {
    expect(
      conditionWarnings(
        {
          a: '{{ triage.result }}',
          b: '{{ triage.result }}',
          operator: 'is_empty',
        },
        GROUPS,
      ),
    ).toEqual([])
  })
})

function conditionCase(label: null | string = null): ConditionCase {
  return {
    conditions: [{ a: `{{ ${label ?? 'x'} }}`, b: 'red', operator: 'equals' }],
    label,
    match: 'all',
  }
}

const RED = conditionCase('Red')
const BLUE = conditionCase('Blue')
const GREEN = conditionCase('Green')

describe('conditionMode', () => {
  it('is boolean when the params have no known mode', () => {
    expect(conditionMode({})).toBe('boolean')
    expect(conditionMode({ mode: 'switch' })).toBe('boolean')
  })

  it('is case when the params say so', () => {
    expect(conditionMode({ mode: 'case' })).toBe('case')
  })
})

describe('caseName', () => {
  it('is the trimmed label', () => {
    expect(caseName({ ...RED, label: ' red ' }, 0)).toBe('red')
  })

  it('trims only the whitespace the API trims', () => {
    expect(caseName({ ...RED, label: '\uFEFFred' }, 0)).toBe('\uFEFFred')
  })

  it('is the position when the label is empty or missing', () => {
    expect(caseName({ ...RED, label: '   ' }, 2)).toBe('Case 3')
    expect(caseName({ ...RED, label: null }, 0)).toBe('Case 1')
  })
})

describe('conditionPorts', () => {
  it('are True and False without a mode', () => {
    expect(conditionPorts({ conditions: [] })).toEqual(['True', 'False'])
  })

  it('are each case name, then No match', () => {
    expect(
      conditionPorts({ cases: [RED, conditionCase()], mode: 'case' }),
    ).toEqual(['Red', 'Case 2', 'No match'])
  })

  it('name junk cases by position', () => {
    expect(
      conditionPorts({ cases: [null, 'red', { label: 7 }], mode: 'case' }),
    ).toEqual(['Case 1', 'Case 2', 'Case 3', 'No match'])
  })

  it('are only No match when cases is not a list', () => {
    expect(conditionPorts({ cases: 'red', mode: 'case' })).toEqual(['No match'])
  })
})

describe('duplicateCaseNames', () => {
  it('is empty when every name is different', () => {
    expect(duplicateCaseNames([RED, BLUE, conditionCase()])).toEqual(new Set())
  })

  it('has every case that shares a label', () => {
    expect(
      duplicateCaseNames([RED, BLUE, { ...GREEN, label: 'Red ' }]),
    ).toEqual(new Set([0, 2]))
  })

  it('has a label that matches the default name of another case', () => {
    expect(
      duplicateCaseNames([conditionCase(), { ...RED, label: 'Case 1' }]),
    ).toEqual(new Set([0, 1]))
  })

  it('has a case named No match', () => {
    expect(duplicateCaseNames([RED, { ...BLUE, label: 'No match' }])).toEqual(
      new Set([1]),
    )
  })
})

describe('addCase', () => {
  it('starts the new case from the first comparison of the last case', () => {
    const last: ConditionCase = {
      conditions: [
        { a: '{{ trigger.env }}', b: 'prod', operator: 'equals' },
        { a: '{{ trigger.team }}', b: 'web', operator: 'equals' },
      ],
      match: 'any',
    }
    const { params } = addCase({ cases: [RED, last], mode: 'case' })
    expect((params.cases as ConditionCase[])[2]).toEqual({
      conditions: [{ a: '{{ trigger.env }}', b: '', operator: 'equals' }],
      match: 'all',
    })
  })

  it('leaves b out for an operator that takes one value', () => {
    const last: ConditionCase = {
      conditions: [{ a: '{{ trigger.env }}', b: null, operator: 'is_empty' }],
      match: 'all',
    }
    const { params } = addCase({ cases: [last], mode: 'case' })
    expect((params.cases as ConditionCase[])[1].conditions).toEqual([
      { a: '{{ trigger.env }}', operator: 'is_empty' },
    ])
  })

  it('starts from a blank comparison when there are no cases', () => {
    const { params } = addCase({ mode: 'case' })
    expect(params.cases).toEqual([
      { conditions: [{ a: '', b: '', operator: 'equals' }], match: 'all' },
    ])
  })

  it('keeps the case ports and moves No match after the new case', () => {
    expect(addCase({ cases: [RED, BLUE], mode: 'case' }).mapping).toEqual([
      0, 1, 3,
    ])
  })

  it('keeps the other params', () => {
    const { params } = addCase({ cases: [], ignore_case: true, mode: 'case' })
    expect(params).toMatchObject({ ignore_case: true, mode: 'case' })
  })
})

describe('removalMapping', () => {
  it('drops the removed port and moves later ports up one', () => {
    expect(removalMapping(4, 1)).toEqual([0, null, 1, 2])
  })
})

describe('removeCase', () => {
  const removed = removeCase({ cases: [RED, BLUE, GREEN], mode: 'case' }, 1)

  it('removes the case', () => {
    expect(removed.params.cases).toEqual([RED, GREEN])
  })

  it('drops its port and moves later ports, No match too, up one', () => {
    expect(removed.mapping).toEqual([0, null, 1, 2])
  })
})

describe('moveCase', () => {
  const moved = moveCase({ cases: [RED, BLUE, GREEN], mode: 'case' }, 0, 2)

  it('moves the case', () => {
    expect(moved.params.cases).toEqual([BLUE, GREEN, RED])
  })

  it('moves the case ports with it and keeps No match last', () => {
    expect(moved.mapping).toEqual([2, 0, 1, 3])
  })
})

describe('switchMode to case', () => {
  const rows = [{ a: '{{ x }}', b: 'red', operator: 'equals' }]
  const switched = switchMode(
    { conditions: rows, ignore_case: true, match: 'any' },
    'case',
  )

  it('makes the conditions and match the first case', () => {
    expect(switched.params).toEqual({
      cases: [{ conditions: rows, match: 'any' }],
      ignore_case: true,
      mode: 'case',
    })
  })

  it('moves True to the first case and False to No match', () => {
    expect(switched.mapping).toEqual([0, 1])
  })

  it('drops no cases', () => {
    expect(switched.droppedCases).toBe(0)
  })

  it('starts from a blank comparison when there are no conditions', () => {
    expect(switchMode({}, 'case').params.cases).toEqual([
      { conditions: [{ a: '', b: '', operator: 'equals' }], match: 'all' },
    ])
  })
})

describe('switchMode to boolean', () => {
  const switched = switchMode(
    {
      cases: [{ ...RED, match: 'any' }, BLUE, GREEN],
      ignore_case: true,
      mode: 'case',
    },
    'boolean',
  )

  it('makes the first case the conditions and match', () => {
    expect(switched.params).toEqual({
      conditions: RED.conditions,
      ignore_case: true,
      match: 'any',
      mode: 'boolean',
    })
  })

  it('moves the first case to True, No match to False, and drops the rest', () => {
    expect(switched.mapping).toEqual([0, null, null, 1])
  })

  it('counts the cases it drops', () => {
    expect(switched.droppedCases).toBe(2)
  })

  it('names the label of the first case, which boolean mode drops', () => {
    expect(switched.droppedLabel).toBe('Red')
  })

  it('drops no label when the first case has none', () => {
    const unlabeled = switchMode(
      { cases: [conditionCase()], mode: 'case' },
      'boolean',
    )
    expect(unlabeled.droppedLabel).toBe('')
  })

  it('starts from a blank comparison when there are no cases', () => {
    const empty = switchMode({ cases: [], mode: 'case' }, 'boolean')
    expect(empty.params.conditions).toEqual([
      { a: '', b: '', operator: 'equals' },
    ])
    expect(empty.params.match).toBe('all')
    expect(empty.mapping).toEqual([1])
  })
})

describe('switchMode to the same mode', () => {
  it('changes nothing', () => {
    const params = { cases: [RED, BLUE], mode: 'case' }
    expect(switchMode(params, 'case')).toEqual({
      droppedCases: 0,
      droppedLabel: '',
      mapping: [0, 1, 2],
      params,
    })
  })

  it('treats a node without a mode as boolean', () => {
    const params = { conditions: RED.conditions }
    expect(switchMode(params, 'boolean').mapping).toEqual([0, 1])
  })
})
