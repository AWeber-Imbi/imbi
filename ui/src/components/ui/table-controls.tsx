import { type ReactNode, useState } from 'react'

import { ChevronDown, ChevronsUpDown, ChevronUp } from 'lucide-react'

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
 * control, is not shown.
 */
export function useTableFacets<K extends string, T>(
  keys: readonly K[],
  values: (row: T, key: K) => string[],
  rows: T[],
  hidden: readonly string[] = [],
) {
  const [facets, setFacets] = useState(
    () =>
      Object.fromEntries(keys.map((k) => [k, [] as string[]])) as Record<
        K,
        string[]
      >,
  )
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
        onClear={() => setFacets({ ...facets, [key]: [] })}
        onToggle={(slug) =>
          setFacets({
            ...facets,
            [key]: facets[key].includes(slug)
              ? facets[key].filter((s) => s !== slug)
              : [...facets[key], slug],
          })
        }
        options={options}
      />
    )
  }
  const clear = () =>
    setFacets(
      Object.fromEntries(keys.map((k) => [k, [] as string[]])) as Record<
        K,
        string[]
      >,
    )
  return { clear, facet, matches }
}

/** A sort header button and the sort it applies to the rows. */
export function useTableSort<K extends string, T>(
  value: (row: T, key: K) => SortValue,
) {
  const [sort, setSort] = useState<null | { dir: -1 | 1; key: K }>(null)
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
          setSort((s) =>
            s?.key === key
              ? { dir: s.dir === 1 ? -1 : 1, key }
              : { dir: 1, key },
          )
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
