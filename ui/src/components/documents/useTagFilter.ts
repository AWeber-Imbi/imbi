import { useCallback, useMemo } from 'react'

import { useUrlSearch } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { toggled } from '@/lib/utils'
import type { Document, TagRef } from '@/types'

import { tagCounts, uniqueTagsFromDocuments } from './documentsHelpers'

/**
 * Tag-rail filter state shared by the document index views: the
 * active tag set, the rail's search text, and the documents that
 * survive both, plus the tag list/counts the rail renders.
 * `searchHaystack` controls which fields the search matches.
 */
export function useTagFilter(
  documents: Document[],
  searchHaystack: (document: Document) => string,
): {
  active: Set<string>
  clear: () => void
  counts: Record<string, number>
  filtered: Document[]
  search: string
  setSearch: (value: string) => void
  tags: TagRef[]
  toggle: (slug: string) => void
} {
  const [params, patch] = useUrlPatch()
  const active = useMemo(() => new Set(params.getAll('tag')), [params])
  const [search, setSearch] = useUrlSearch()

  const tags = useMemo(() => uniqueTagsFromDocuments(documents), [documents])
  const counts = useMemo(() => tagCounts(documents), [documents])

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    return documents.filter((n) => {
      for (const slug of active) {
        if (!n.tags.some((t) => t.slug === slug)) return false
      }
      if (!q) return true
      return searchHaystack(n).toLowerCase().includes(q)
    })
  }, [documents, active, search, searchHaystack])

  const toggle = useCallback(
    (slug: string) => patch({ tag: toggled(active, slug) }),
    [active, patch],
  )

  const clear = useCallback(() => patch({ tag: null }), [patch])

  return { active, clear, counts, filtered, search, setSearch, tags, toggle }
}
