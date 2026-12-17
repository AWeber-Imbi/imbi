import { useCallback, useEffect } from 'react'

import { useNavigate, useParams } from 'react-router-dom'

import { lastSearch } from '@/lib/lastSearch'

export type ViewMode = 'create' | 'detail' | 'edit' | 'list'

interface AdminNavState {
  createPath: string
  detailPath: (slug: string) => string
  editPath: (slug: string) => string
  goToCreate: () => void
  goToDetail: (slug: string) => void
  goToEdit: (slug: string) => void
  goToList: () => void
  listPath: string
  slug: null | string
  viewMode: ViewMode
}

/**
 * List, detail, create, and edit routes for one admin page. The page is
 * `/settings/<scope>/<section>` unless `basePath` names a different list
 * path.
 */
export function useAdminNav(basePath?: string): AdminNavState {
  const { action, scope, section, slug } = useParams<{
    action?: string
    scope?: string
    section?: string
    slug?: string
  }>()
  const navigate = useNavigate()

  let viewMode: ViewMode = 'list'
  let itemSlug: null | string = null

  if (slug === 'new') {
    viewMode = 'create'
  } else if (slug) {
    itemSlug = slug
    viewMode = action === 'edit' ? 'edit' : 'detail'
  }

  const base = basePath ?? `/settings/${scope}/${section}`

  const listPath = base
  const createPath = `${base}/new`

  const detailPath = useCallback(
    (s: string) => `${base}/${encodeURIComponent(s)}`,
    [base],
  )

  const editPath = useCallback(
    (s: string) => `${base}/${encodeURIComponent(s)}/edit`,
    [base],
  )

  // The list keeps its search, filters and sort in the query: go back to
  // the list as it was, not to a bare one.
  const goToList = useCallback(
    () => navigate(listPath + lastSearch(listPath)),
    [navigate, listPath],
  )

  const goToCreate = useCallback(
    () => navigate(createPath),
    [navigate, createPath],
  )

  const goToDetail = useCallback(
    (s: string) => navigate(detailPath(s)),
    [navigate, detailPath],
  )

  const goToEdit = useCallback(
    (s: string) => navigate(editPath(s)),
    [navigate, editPath],
  )

  useEffect(() => {
    if (viewMode === 'edit' || viewMode === 'create') {
      window.scrollTo({ behavior: 'instant', top: 0 })
    }
  }, [viewMode])

  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if (shouldIgnoreHotkey(event)) return
      if (event.key === 'e' && viewMode === 'detail' && itemSlug) {
        event.preventDefault()
        goToEdit(itemSlug)
      } else if (
        event.key === 'Escape' &&
        (viewMode === 'edit' || viewMode === 'create')
      ) {
        event.preventDefault()
        goToList()
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [viewMode, itemSlug, goToEdit, goToList])

  return {
    createPath,
    detailPath,
    editPath,
    goToCreate,
    goToDetail,
    goToEdit,
    goToList,
    listPath,
    slug: itemSlug,
    viewMode,
  }
}

function hasOpenOverlay(): boolean {
  // Radix marks open dialogs, popovers, menus, etc. with data-state="open".
  // Any open overlay should swallow these hotkeys so they don't fight it.
  return document.querySelector('[data-state="open"]') !== null
}

function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  if (target.isContentEditable) return true
  if (target.closest('[contenteditable="true"], [contenteditable=""]'))
    return true
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT'
}

function shouldIgnoreHotkey(event: KeyboardEvent): boolean {
  if (event.defaultPrevented || event.repeat) return true
  if (event.ctrlKey || event.metaKey || event.altKey) return true
  if (isTypingTarget(event.target)) return true
  return hasOpenOverlay()
}
