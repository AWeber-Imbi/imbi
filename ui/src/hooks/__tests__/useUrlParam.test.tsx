import React from 'react'

import { MemoryRouter, useLocation } from 'react-router-dom'

import { act, renderHook } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { useSort } from '@/components/ui/sortable'
import { useTableFacets, useTableSort } from '@/components/ui/table-controls'

import { useUrlFlag, useUrlParam } from '../useUrlParam'
import { useUrlPatch } from '../useUrlPatch'

type Row = { name: string; size: number }

function setup<T>(url: string, hook: () => T) {
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <MemoryRouter initialEntries={[url]}>{children}</MemoryRouter>
  )
  return renderHook(() => ({ search: useLocation().search, value: hook() }), {
    wrapper,
  }).result
}

const ROWS: Row[] = [
  { name: 'b', size: 1 },
  { name: 'a', size: 2 },
  { name: '', size: 3 },
]
const SORT = { name: (r: Row) => r.name, size: (r: Row) => r.size }

describe('useUrlParam', () => {
  it('reads a linked value and leaves the fallback out of the URL', () => {
    const r = setup('/x?tab=b&q=1', () =>
      useUrlParam<'a' | 'b'>('tab', 'a', ['a', 'b']),
    )
    expect(r.current.value[0]).toBe('b')
    act(() => r.current.value[1]('a'))
    expect(r.current.search).toBe('?q=1')
  })

  it('reads a value that is not allowed as the fallback', () => {
    const r = setup('/x?tab=zzz', () =>
      useUrlParam<'a' | 'b'>('tab', 'a', ['a', 'b']),
    )
    expect(r.current.value[0]).toBe('a')
  })

  it('turns a flag on and off', () => {
    const r = setup('/x', () => useUrlFlag('on'))
    act(() => r.current.value[1](true))
    expect(r.current.search).toBe('?on=1')
    act(() => r.current.value[1](false))
    expect(r.current.search).toBe('')
  })

  it('changes several params in one navigation', () => {
    const r = setup('/x?a=1&b=2', () => useUrlPatch())
    act(() => r.current.value[1]({ a: null, b: ['3', '4'], c: '5' }))
    expect(r.current.search).toBe('?b=3&b=4&c=5')
  })

  it('keeps the hash', () => {
    const r = setup('/x?a=1#section', () => ({
      hash: useLocation().hash,
      patch: useUrlPatch()[1],
    }))
    act(() => r.current.value.patch({ a: '2' }))
    expect(r.current.search).toBe('?a=2')
    expect(r.current.value.hash).toBe('#section')
  })

  it('keeps both changes of two setters in one event', () => {
    const r = setup('/x', () => ({
      a: useUrlParam('a', ''),
      b: useUrlFlag('b'),
    }))
    act(() => {
      r.current.value.a[1]('1')
      r.current.value.b[1](true)
    })
    expect(r.current.search).toBe('?a=1&b=1')
  })
})

describe('table state in the URL', () => {
  it('sorts from a link, and drops the initial sort from the URL', () => {
    const r = setup('/x?sort=size&dir=desc', () =>
      useSort(ROWS, SORT, { dir: 'asc', key: 'name' }),
    )
    expect(r.current.value.sorted.map((x) => x.size)).toEqual([3, 2, 1])
    act(() => r.current.value.toggle('name'))
    expect(r.current.search).toBe('')
    expect(r.current.value.sorted.map((x) => x.name)).toEqual(['a', 'b', ''])
  })

  it('ignores a sort key that the table does not have', () => {
    const r = setup('/x?sort=toString', () => ({
      sort: useSort(ROWS, SORT),
      table: useTableSort(['name'], (row: Row) => row.name),
    }))
    expect(r.current.value.sort.key).toBeNull()
    expect(r.current.value.table.sorted(ROWS)).toEqual(ROWS)
  })

  it('keeps the sorts of two tables apart by scope', () => {
    const r = setup('/x', () => ({
      one: useSort(ROWS, SORT, undefined, 'one.'),
      two: useSort(ROWS, SORT, undefined, 'two.'),
    }))
    act(() => r.current.value.one.toggle('size'))
    expect(r.current.search).toBe('?one.dir=desc&one.sort=size')
    expect(r.current.value.two.key).toBeNull()
  })

  it('filters from a link, with empty values', () => {
    const r = setup('/x?name=a&name=', () =>
      useTableFacets(['name'] as const, (row: Row) => [row.name], ROWS),
    )
    expect(ROWS.filter(r.current.value.matches).map((x) => x.name)).toEqual([
      'a',
      '',
    ])
    act(() => r.current.value.clear())
    expect(r.current.search).toBe('')
  })
})
