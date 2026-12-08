import type { ReactNode } from 'react'

import { Route, Routes } from 'react-router-dom'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { Document } from '@/types'

import { DocumentsIndexPage } from '../DocumentsIndexPage'

const doc = (id: string, title: string) =>
  ({
    content: '',
    created_at: '2026-12-01',
    created_by: 'ann@example.com',
    id,
    tags: [],
    title,
  }) as unknown as Document

const DOCS = vi.hoisted(() => ({ list: [] as Document[] }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  listOrgDocuments: vi.fn(),
  listProjectTypes: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, isAdmin: false }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useUserDisplayNames', () => ({
  useUserDisplayNames: () => ({ displayNames: new Map() }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: null }) }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/documents/NewDocumentMenu', () => ({
  NewDocumentMenu: () => null,
}))

// The reader itself is covered elsewhere: a stub puts a fixed body in
// the page frame, or shows the list.
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/documents/DocumentsTab', () => ({
  DocumentsTab: ({
    initialDocumentId,
    readerFrame,
    renderList,
  }: {
    initialDocumentId?: string
    readerFrame: (d: Document, actions: ReactNode, body: ReactNode) => ReactNode
    renderList: (ctx: object) => ReactNode
  }) => {
    const document = DOCS.list.find((d) => d.id === initialDocumentId)
    if (!document)
      return renderList({
        documents: DOCS.list,
        onCreate: vi.fn(),
        onOpen: vi.fn(),
        onTogglePin: vi.fn(),
      })
    return readerFrame(document, <span>Reader actions</span>, <p>Body</p>)
  },
}))

function renderAt(path: string, stored?: string[]) {
  vi.mocked(localStorage.getItem).mockImplementation((key) =>
    key === 'documents.tabs.acme' && stored ? JSON.stringify(stored) : null,
  )
  vi.mocked(endpoints.listOrgDocuments).mockResolvedValue(DOCS.list)
  vi.mocked(endpoints.listProjectTypes).mockResolvedValue([])
  window.history.pushState({}, '', path)
  return render(
    <Routes>
      <Route
        element={<DocumentsIndexPage />}
        path="/documents/:subId?/:subAction?"
      />
    </Routes>,
  )
}

const tabNames = () =>
  screen.getAllByRole('tab').map((t) => t.textContent ?? '')

const lastStored = () =>
  vi
    .mocked(localStorage.setItem)
    .mock.calls.filter(([key]) => key === 'documents.tabs.acme')
    .at(-1)?.[1]

describe('DocumentsIndexPage tabs', () => {
  beforeEach(() => {
    DOCS.list = [doc('d1', 'Alpha'), doc('d2', 'Beta'), doc('d3', 'Gamma')]
  })

  it('puts the title in the breadcrumb and heading', async () => {
    renderAt('/documents/d1')
    expect(
      screen.getByRole('heading', { level: 1, name: 'Alpha' }),
    ).toBeInTheDocument()
    const crumb = screen.getByRole('navigation', { name: 'Breadcrumb' })
    expect(
      within(crumb).getByRole('link', { name: 'Documents' }),
    ).toHaveAttribute('href', '/documents')
    expect(within(crumb).getByText('Alpha')).toBeInTheDocument()
    expect(screen.getByText('Reader actions')).toBeInTheDocument()
  })

  it('adds a tab for an opened document and stores the list', async () => {
    renderAt('/documents/d2', ['d1'])
    await waitFor(() =>
      expect(tabNames()).toEqual([
        'Activity feed',
        'Index (3)',
        'Alpha',
        'Beta',
      ]),
    )
    expect(screen.getByRole('tab', { name: 'Beta' })).toHaveAttribute(
      'aria-selected',
      'true',
    )
    expect(lastStored()).toBe('["d1","d2"]')
  })

  it('closes the open tab and moves right, then left, then to the index', async () => {
    renderAt('/documents/d2', ['d1', 'd2', 'd3'])
    await screen.findByRole('tab', { name: 'Gamma' })

    fireEvent.click(screen.getByRole('button', { name: 'Close Beta' }))
    await screen.findByRole('heading', { level: 1, name: 'Gamma' })
    expect(lastStored()).toBe('["d1","d3"]')

    fireEvent.click(screen.getByRole('button', { name: 'Close Gamma' }))
    await screen.findByRole('heading', { level: 1, name: 'Alpha' })

    fireEvent.click(screen.getByRole('button', { name: 'Close Alpha' }))
    await waitFor(() =>
      expect(tabNames()).toEqual(['Activity feed', 'Index (3)']),
    )
    expect(screen.getByRole('tab', { name: 'Activity feed' })).toHaveAttribute(
      'aria-selected',
      'true',
    )
    expect(lastStored()).toBe('[]')
  })

  it('goes back to the list from a document by the Index tab', async () => {
    renderAt('/documents/d1', ['d1'])
    const index = await screen.findByRole('tab', { name: 'Index (3)' })
    fireEvent.mouseDown(index, { button: 0 })
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: 'Index (3)' })).toHaveAttribute(
        'aria-selected',
        'true',
      ),
    )
    expect(
      screen.queryByRole('heading', { level: 1, name: 'Alpha' }),
    ).toBeNull()
    expect(tabNames()).toEqual(['Activity feed', 'Index (3)', 'Alpha'])
  })

  it('closes a tab on middle-click', async () => {
    renderAt('/documents/d1', ['d1', 'd2'])
    const beta = await screen.findByRole('tab', { name: 'Beta' })
    fireEvent(beta, new MouseEvent('auxclick', { bubbles: true, button: 1 }))
    await waitFor(() =>
      expect(tabNames()).toEqual(['Activity feed', 'Index (3)', 'Alpha']),
    )
  })

  it('drops ids that fail to load', async () => {
    renderAt('/documents/d1', ['gone', 'd1'])
    await waitFor(() => expect(lastStored()).toBe('["d1"]'))
  })

  it('keeps at most ten tabs, dropping the oldest', async () => {
    DOCS.list = Array.from({ length: 11 }, (_, i) => doc(`d${i}`, `Doc ${i}`))
    const ten = DOCS.list.slice(0, 10).map((d) => d.id)
    renderAt('/documents/d10', ten)
    await waitFor(() =>
      expect(lastStored()).toBe(JSON.stringify([...ten.slice(1), 'd10'])),
    )
  })
})
