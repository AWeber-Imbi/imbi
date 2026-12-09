import type { ReactNode } from 'react'

import { SortButton, type SortState } from '@/components/ui/sortable'
import { headerWithFilter } from '@/components/ui/table-controls'

/** The sortable header of a column, with an optional header facet. */
export function sortHeader<K extends string>(
  sort: SortState<K>,
  key: K,
  label: string,
  filter?: ReactNode,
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
