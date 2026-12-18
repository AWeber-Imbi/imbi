import { useCallback, useEffect, useMemo } from 'react'

import { useNavigate } from 'react-router-dom'

import { useStoredState } from '@/components/agents/useStoredState'
import { lastSearch } from '@/lib/lastSearch'
import type { Document } from '@/types'

import { documentTitle } from './documentsHelpers'

/** The most document tabs kept open; opening one more drops the oldest. */
const MAX_DOCUMENT_TABS = 10

export interface DocumentTabsState {
  activeId?: string
  close: (id: string) => void
  ids: string[]
  select: (id: null | string) => void
  titles: Map<string, string>
}

/**
 * The open document tabs of one organization, kept in localStorage.
 * The document in the URL (`activeId`) gets a tab; ids not in the
 * loaded `documents` are dropped.
 */
export function useDocumentTabs(
  orgSlug: string,
  activeId: string | undefined,
  documents: Document[] | undefined,
): DocumentTabsState {
  const navigate = useNavigate()
  const [ids, setIds] = useStoredState<string[]>(
    `documents.tabs.${orgSlug}`,
    [],
    (raw) =>
      Array.isArray(raw)
        ? raw.filter((v): v is string => typeof v === 'string')
        : undefined,
  )
  const openId = activeId === 'new' ? undefined : activeId

  useEffect(() => {
    if (!openId) return
    setIds((cur) =>
      cur.includes(openId) ? cur : [...cur, openId].slice(-MAX_DOCUMENT_TABS),
    )
  }, [openId, setIds])

  useEffect(() => {
    if (!documents) return
    const known = new Set(documents.map((d) => d.id))
    setIds((cur) =>
      cur.every((id) => known.has(id))
        ? cur
        : cur.filter((id) => known.has(id)),
    )
  }, [documents, setIds])

  const titles = useMemo(
    () => new Map((documents ?? []).map((d) => [d.id, documentTitle(d)])),
    [documents],
  )

  const select = useCallback(
    (id: null | string) =>
      navigate(
        id
          ? `/documents/${encodeURIComponent(id)}`
          : `/documents${lastSearch('/documents')}`,
      ),
    [navigate],
  )

  // Closing the open tab moves to the tab on its right, else on its
  // left, else to the index.
  const close = (id: string) => {
    const at = ids.indexOf(id)
    const rest = ids.filter((v) => v !== id)
    setIds(rest)
    if (id === openId) select(rest[at] ?? rest[at - 1] ?? null)
  }

  return { activeId: openId, close, ids, select, titles }
}
