import { describe, expect, it } from 'vitest'

import {
  activeCount,
  fieldFilters,
  NO_FILTERS,
  readFilters,
  toggleFieldValue,
  writeFilters,
} from '../taskFilters'

describe('swarm runs filter', () => {
  it('keeps the switch in the address and counts it', () => {
    const filters = { ...NO_FILTERS, swarmRuns: true }
    const search = writeFilters('', filters)
    expect(search).toBe('?swarm_runs=1')
    expect(readFilters(search).swarmRuns).toBe(true)
    expect(activeCount(filters)).toBe(1)
    expect(writeFilters(search, NO_FILTERS)).toBe('')
  })
})

describe('owner filter', () => {
  it('keeps the owners in the address and counts them', () => {
    const filters = { ...NO_FILTERS, owners: ['me'] }
    const search = writeFilters('', filters)
    expect(search).toBe('?owner=me')
    expect(readFilters(search).owners).toEqual(['me'])
    expect(activeCount(filters)).toBe(1)
  })
})

describe('project filter', () => {
  it('keeps the project ids in the address and counts them', () => {
    const filters = { ...NO_FILTERS, projects: ['p-1', 'p-2'] }
    const search = writeFilters('', filters)
    expect(search).toBe('?project=p-1&project=p-2')
    expect(readFilters(search).projects).toEqual(['p-1', 'p-2'])
    expect(activeCount(filters)).toBe(1)
    expect(writeFilters(search, NO_FILTERS)).toBe('')
  })
})

describe('fieldFilters', () => {
  it('sends a value with a comma as eq, and keeps it in the address', () => {
    const filters = {
      ...NO_FILTERS,
      fields: { area: ['a,b'], sev: ['1', '2'] },
    }
    const sent = fieldFilters(filters)
    expect(sent).toEqual(['area:eq:a,b', 'sev:in:1,2'])
    const search = sent.map((f) => `filter=${encodeURIComponent(f)}`)
    expect(readFilters(`?${search.join('&')}`).fields).toEqual(filters.fields)
  })

  it('leaves out a value with a comma among others', () => {
    const filters = { ...NO_FILTERS, fields: { area: ['a,b', 'c'] } }
    expect(fieldFilters(filters)).toEqual(['area:in:c'])
  })
})

describe('toggleFieldValue', () => {
  it('selects a value with a comma alone', () => {
    expect(toggleFieldValue(['c'], 'a,b')).toEqual(['a,b'])
    expect(toggleFieldValue(['a,b'], 'c')).toEqual(['c'])
    expect(toggleFieldValue(['c'], 'd')).toEqual(['c', 'd'])
    expect(toggleFieldValue(['c', 'd'], 'c')).toEqual(['d'])
  })
})
