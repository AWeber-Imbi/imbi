import { type ReactNode } from 'react'

import { ChevronDown, ChevronsUpDown, ChevronUp } from 'lucide-react'

import { useUrlPatch } from '@/hooks/useUrlPatch'
import { toggled } from '@/lib/utils'

import { Button } from './button'
import { FilterPopover } from './filter-popover'

type SortValue = number | string

/** The class of a ghost sort button in a column header. */
export const SORT_BUTTON_CLASS =
  'hover:text-primary h-auto gap-1 rounded-sm p-0 font-[inherit] text-[length:inherit] text-inherit hover:bg-transparent [&_svg]:size-3'

/** A column header with a filter control after the title. */
export function headerWithFilter(text: ReactNode, control: ReactNode) {
  return (
    <span className="flex items-center gap-1 whitespace-nowrap">
      {text}
      {control}
    </span>
  )
}

/**
 * Multi-select facet filters. A row matches a facet when no option is
 * selected, or when one of its values is selected. The options of a
 * facet are the values of `rows`, with their row counts. A facet whose
 * key is in `hidden` does not filter: its column, and so its only filter
 * control, is not shown. The selection is in the URL, in one search param
 * per facet, named for its key. Give each of two tables on one page its
 * own `scope`, the prefix of its params.
 */
export function useTableFacets<K extends string, T>(
  keys: readonly K[],
  values: (row: T, key: K) => string[],
  rows: T[],
  hidden: readonly string[] = [],
  scope = '',
) {
  const [params, patch] = useUrlPatch()
  const facets = Object.fromEntries(
    keys.map((k) => [k, params.getAll(scope + k)]),
  ) as Record<K, string[]>
  const matches = (row: T) =>
    keys.every(
      (k) =>
        facets[k].length === 0 ||
        hidden.includes(k) ||
        values(row, k).some((v) => facets[k].includes(v)),
    )
  const facet = (
    key: K,
    label: string,
    labelOf: (slug: string) => string = (slug) => slug,
    // Options to list even when no row has them, with a zero count.
    always: readonly string[] = [],
    // ``button`` is for a filter bar, ``icon`` for a column header.
    variant: 'button' | 'icon' = 'icon',
  ) => {
    const counts = new Map<string, number>(always.map((v) => [v, 0]))
    for (const row of rows)
      for (const v of new Set(values(row, key)))
        counts.set(v, (counts.get(v) ?? 0) + 1)
    const options = [...counts]
      .map(([slug, count]) => ({ count, label: labelOf(slug), slug }))
      .sort((a, b) => a.label.localeCompare(b.label))
    return (
      <FilterPopover
        activeFilters={new Set(facets[key])}
        label={label}
        onClear={() => patch({ [scope + key]: null })}
        onToggle={(slug) =>
          patch({ [scope + key]: toggled(facets[key], slug) })
        }
        options={options}
        variant={variant}
      />
    )
  }
  const clear = () =>
    patch(Object.fromEntries(keys.map((k) => [scope + k, null])))
  return { clear, facet, matches }
}

/**
 * A sort header button and the sort it applies to the rows. The sort is in
 * the URL, in `sort` and `dir`; a `sort` that is not in `keys` is ignored.
 */
export function useTableSort<K extends string, T>(
  keys: readonly K[],
  value: (row: T, key: K) => SortValue,
) {
  const [params, patch] = useUrlPatch()
  const sortKey = keys.find((k) => k === params.get('sort'))
  const sort = sortKey && {
    dir: params.get('dir') === 'desc' ? -1 : 1,
    key: sortKey,
  }
  const sortButton = (key: K, text: string) => {
    const active = sort?.key === key
    const Icon = !active
      ? ChevronsUpDown
      : sort.dir === 1
        ? ChevronUp
        : ChevronDown
    return (
      <Button
        className={SORT_BUTTON_CLASS}
        onClick={() =>
          patch({
            dir: active && sort.dir === 1 ? 'desc' : 'asc',
            sort: key,
          })
        }
        type="button"
        variant="ghost"
      >
        {text}
        {active && (
          <span className="sr-only">
            {/* oxlint-disable-next-line plural/no-inline-plural -- a sort direction, not a count */}
            , sorted {sort.dir === 1 ? 'ascending' : 'descending'}
          </span>
        )}
        <Icon
          className={`size-3.5 shrink-0 ${active ? '' : 'text-tertiary/50'}`}
        />
      </Button>
    )
  }
  const sorted = (rows: T[]) =>
    sort
      ? [...rows].sort((a, b) => {
          const x = value(a, sort.key)
          const y = value(b, sort.key)
          return (
            sort.dir *
            (typeof x === 'string' ? x.localeCompare(String(y)) : x - Number(y))
          )
        })
      : rows
  return { sortButton, sorted }
}
