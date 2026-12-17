import type * as React from 'react'
import { useMemo, useState } from 'react'

import { ChevronDown, ChevronsUpDown, ChevronUp } from 'lucide-react'

import { useUrlPatch } from '@/hooks/useUrlPatch'

import { Button } from './button'
import { headerWithFilter, SORT_BUTTON_CLASS } from './table-controls'

export type SortDir = 'asc' | 'desc'

export interface SortState<K extends string> {
  ariaSort: (key: K) => 'ascending' | 'descending' | undefined
  dir: SortDir
  key: K | null
  toggle: (key: K) => void
}

type SortValue = Date | null | number | string | undefined

export function SortButton<K extends string>({
  children,
  column,
  sort,
}: {
  children: React.ReactNode
  column: K
  sort: SortState<K>
}) {
  const active = sort.key === column
  const Icon = !active
    ? ChevronsUpDown
    : sort.dir === 'asc'
      ? ChevronUp
      : ChevronDown
  return (
    <Button
      className={SORT_BUTTON_CLASS}
      onClick={() => sort.toggle(column)}
      type="button"
      variant="ghost"
    >
      {children}
      <Icon className={`size-3 shrink-0${active ? '' : ' text-tertiary/50'}`} />
    </Button>
  )
}

/** A ``<th>`` (or a grid header ``<div>``) with a sort button. */
export function SortHeader<K extends string>({
  as: Tag = 'th',
  children,
  className,
  column,
  sort,
}: {
  as?: 'div' | 'th'
  children: React.ReactNode
  className?: string
  column: K
  sort: SortState<K>
}) {
  return (
    <Tag
      aria-sort={sort.ariaSort(column)}
      className={className}
      role={Tag === 'div' ? 'columnheader' : undefined}
    >
      <SortButton column={column} sort={sort}>
        {children}
      </SortButton>
    </Tag>
  )
}

/**
 * The ``AdminTable`` header fields of a sortable column: the sort
 * button, with an optional header facet after it.
 */
export function sortHeader<K extends string>(
  sort: SortState<K>,
  key: K,
  label: string,
  filter?: React.ReactNode,
) {
  const button = (
    <SortButton column={key} sort={sort}>
      {label}
    </SortButton>
  )
  return {
    ariaSort: sort.ariaSort(key),
    header: filter ? headerWithFilter(button, filter) : button,
    key,
  }
}

/**
 * Client-side column sort for report tables.
 *
 * ``accessors`` must be stable (module scope or memoized). With no
 * ``initial`` key the rows keep their incoming (server) order until a
 * header is clicked. A first click sorts numbers high-to-low and text
 * A-to-Z; empty values always sort last.
 *
 * The sort is in the URL, in the `sort` and `dir` search params, when it is
 * not the initial one. Give each of two tables on one page its own `scope`,
 * the prefix of its params. A `scope` of null keeps the sort out of the
 * URL, for a table that a link cannot open.
 */
export function useSort<T, K extends string>(
  rows: readonly T[],
  accessors: Record<K, (row: T) => SortValue>,
  initial?: { dir: SortDir; key: NoInfer<K> },
  scope: null | string = '',
): SortState<K> & { sorted: T[] } {
  const [params, patch] = useUrlPatch()
  const [local, setLocal] = useState<{ dir: SortDir; key: K }>()
  const urlKey =
    scope === null ? (local?.key ?? null) : params.get(`${scope}sort`)
  const urlDir = scope === null ? local?.dir : params.get(`${scope}dir`)
  const inUrl = urlKey !== null && Object.keys(accessors).includes(urlKey)
  const key = inUrl ? (urlKey as K) : (initial?.key ?? null)
  const dir: SortDir = inUrl
    ? urlDir === 'desc'
      ? 'desc'
      : 'asc'
    : (initial?.dir ?? 'asc')

  const sorted = useMemo(() => {
    if (key === null) return [...rows]
    const get = accessors[key]
    const sign = dir === 'asc' ? 1 : -1
    // Read each row's value once, not on every comparison.
    return rows
      .map((row) => [get(row), row] as const)
      .sort(([av], [bv]) => {
        if (av == null || av === '') return bv == null || bv === '' ? 0 : 1
        if (bv == null || bv === '') return -1
        return sign * compare(av, bv)
      })
      .map(([, row]) => row)
  }, [rows, accessors, key, dir])

  const toggle = (next: K) => {
    let nextDir: SortDir = dir === 'asc' ? 'desc' : 'asc'
    if (next !== key) {
      const sample = rows.map(accessors[next]).find((v) => v != null)
      nextDir = typeof sample === 'string' ? 'asc' : 'desc'
    }
    if (scope === null) {
      setLocal({ dir: nextDir, key: next })
      return
    }
    const isInitial = next === initial?.key && nextDir === initial.dir
    patch({
      [`${scope}dir`]: isInitial ? null : nextDir,
      [`${scope}sort`]: isInitial ? null : next,
    })
  }

  const ariaSort = (col: K) =>
    col !== key ? undefined : dir === 'asc' ? 'ascending' : 'descending'

  return { ariaSort, dir, key, sorted, toggle }
}

const collator = new Intl.Collator(undefined, {
  numeric: true,
  sensitivity: 'base',
})

function compare(a: Exclude<SortValue, null | undefined>, b: typeof a) {
  if (typeof a === 'string' && typeof b === 'string')
    return collator.compare(a, b)
  return Number(a) - Number(b)
}
