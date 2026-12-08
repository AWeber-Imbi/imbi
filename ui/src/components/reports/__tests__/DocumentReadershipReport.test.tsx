import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, within } from '@/test/utils'

import { DocumentReadershipReport } from '../DocumentReadershipReport'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ getOrgDocumentAnalytics: vi.fn() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const rows = [
  { document_id: 'd1', readers: 2, title: 'Alpha', views: 9 },
  { document_id: 'd2', readers: 7, title: 'Beta', views: 3 },
]

describe('DocumentReadershipReport', () => {
  beforeEach(() => {
    vi.mocked(endpoints.getOrgDocumentAnalytics).mockResolvedValue(rows)
  })

  it('shows a skeleton while a view loads', () => {
    vi.mocked(endpoints.getOrgDocumentAnalytics).mockReturnValue(
      new Promise(() => {}),
    )
    const { container } = render(<DocumentReadershipReport />)
    expect(container.querySelector('[aria-busy="true"]')).toBeInTheDocument()
  })

  it('links each document and sorts from the header', async () => {
    render(<DocumentReadershipReport />)
    expect(await screen.findByRole('link', { name: 'Alpha' })).toHaveAttribute(
      'href',
      '/documents/d1',
    )
    fireEvent.click(screen.getByRole('button', { name: /Readers/ }))
    const body = screen.getAllByRole('rowgroup')[1]
    expect(
      within(body)
        .getAllByRole('link')
        .map((l) => l.textContent),
    ).toEqual(['Beta', 'Alpha'])
  })
})
