import { beforeEach, describe, expect, it, vi } from 'vitest'

import { getPRActivity } from '@/api/endpoints'
import { act, fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { PRActivityReport } from '../PRActivityReport'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ getPRActivity: vi.fn() }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const row = (login: string, merged: number, created: number) => ({
  avatar_url: null,
  closed: 0,
  created,
  display_name: login.toUpperCase(),
  email: null,
  login,
  merged,
  open: 0,
})

/** The member cells in table order: avatar initial, then name. */
const members = () =>
  within(screen.getByRole('table', { name: 'PR activity by member' }))
    .getAllByRole('row')
    .slice(1, -1)
    .map((r) => within(r).getAllByRole('cell')[0].textContent)

describe('PRActivityReport', () => {
  beforeEach(() => {
    vi.mocked(getPRActivity).mockResolvedValue({
      members: 2,
      rows: [row('ann', 1, 5), row('bob', 3, 2)],
      since: '2026-11-08',
    })
  })

  it('shows skeleton rows while it loads', () => {
    vi.mocked(getPRActivity).mockReturnValue(new Promise(() => {}))
    render(<PRActivityReport />)
    expect(
      screen.getAllByRole('row').filter((r) => r.getAttribute('aria-busy')),
    ).toHaveLength(8)
  })

  it('shows the date of the URL in the picker after Back', async () => {
    window.history.replaceState(null, '', '/?since=2026-10-01')
    render(<PRActivityReport />)
    const picker = screen.getByLabelText('Since')
    expect(picker).toHaveValue('10/01/2026')
    act(() => {
      window.history.pushState(null, '', '/?since=2026-09-15')
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
    await waitFor(() => expect(picker).toHaveValue('09/15/2026'))
  })

  it('sorts by merged, then by created on a header click', async () => {
    render(<PRActivityReport />)
    await waitFor(() => expect(members()).toEqual(['BBOB', 'AANN']))
    fireEvent.click(screen.getByRole('button', { name: /Created/ }))
    expect(members()).toEqual(['AANN', 'BBOB'])
  })

  it('filters members from the Member header, with totals to match', async () => {
    render(<PRActivityReport />)
    await waitFor(() => expect(members()).toHaveLength(2))
    fireEvent.click(screen.getByRole('button', { name: 'Filter by member' }))
    fireEvent.click(within(await screen.findByRole('dialog')).getByText('ANN'))
    await waitFor(() => expect(members()).toEqual(['AANN']))
    expect(screen.getByText('Total (1)')).toBeInTheDocument()
  })
})
