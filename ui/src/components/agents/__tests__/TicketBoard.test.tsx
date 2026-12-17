import { beforeEach, describe, expect, it, vi } from 'vitest'

import { getTicketSchema, listAllTickets, updateTicket } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { TicketListItem } from '@/types'

import { TicketBoard } from '../TicketBoard'

const held = vi.hoisted(() => ({ manage: true }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  getTicketSchema: vi.fn(),
  listAgents: vi.fn(async () => []),
  listAllTickets: vi.fn(),
  updateTicket: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) => name !== 'ticket:manage' || held.manage,
}))

const ticket = (over: Partial<TicketListItem>) =>
  ({
    backlog_rank: null,
    custom_fields: {},
    priority: 'normal',
    status: 'open',
    title: over.short_id,
    ...over,
  }) as TicketListItem

const WIDTH = 300

beforeEach(() => {
  vi.clearAllMocks()
  held.manage = true
  vi.mocked(getTicketSchema).mockResolvedValue({
    filterable: [{ enum: ['build', 'code_review'], field: 'stage' }],
    sections: [],
  })
  vi.mocked(listAllTickets).mockResolvedValue([
    ticket({ custom_fields: { stage: 'build' }, short_id: 'T-1' }),
    ticket({
      backlog_rank: 1,
      custom_fields: { stage: 'build' },
      short_id: 'T-2',
    }),
    ticket({ short_id: 'T-3' }),
    ticket({ custom_fields: { stage: 'old' }, short_id: 'T-4' }),
  ])
  // jsdom has no layout: put the columns side by side.
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(
    function (this: Element) {
      const column = this.closest('section')
      // The card that moves is not in a column: dnd-kit gives its place.
      const overlay = this.closest<HTMLElement>('[style*="left"]')
      const x = column
        ? [...document.querySelectorAll('section')].indexOf(column) * WIDTH
        : parseFloat(overlay?.style.left ?? '0')
      return new DOMRect(x, 0, WIDTH - 10, 100)
    },
  )
})

const board = () =>
  render(<TicketBoard filter={{ team: ['platform'] }} orgSlug="acme" />)

const column = (name: string) => screen.getByRole('region', { name })

/** Moves a card one column to the right with the keyboard. */
async function moveRight(title: string) {
  const grip = await screen.findByRole('button', { name: `Move ${title}` })
  grip.focus()
  fireEvent.keyDown(grip, { code: 'Space' })
  await screen.findByText('Over Build.')
  // The sensor listens for the next keys after this task.
  await new Promise((resolve) => setTimeout(resolve))
  fireEvent.keyDown(document, { code: 'ArrowRight' })
  await screen.findByText('Over Code review.')
  fireEvent.keyDown(document, { code: 'Space' })
}

describe('TicketBoard', () => {
  it('has a column for each stage, with the tickets in order', async () => {
    board()
    await screen.findByText('Code review')
    expect(
      screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent),
    ).toEqual(['No stage1', 'Build2', 'Code review0', 'Old1'])
    expect(
      within(column('Build'))
        .getAllByRole('link')
        .map((a) => a.textContent),
    ).toEqual(['T-2', 'T-1'])
    expect(listAllTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ team: ['platform'] }),
      expect.anything(),
    )
  })

  it('sets the stage with the keyboard', async () => {
    vi.mocked(updateTicket).mockReturnValue(new Promise(() => {}))
    board()
    await moveRight('T-1')
    await waitFor(() =>
      expect(updateTicket).toHaveBeenCalledWith('acme', 'T-1', {
        custom_fields: { stage: 'code_review' },
      }),
    )
    expect(
      within(column('Code review')).getByText('T-1', { selector: 'a' }),
    ).toBeInTheDocument()
  })

  it('puts a refused card back, with the reason', async () => {
    vi.mocked(updateTicket).mockRejectedValue(new Error('Not permitted'))
    board()
    await moveRight('T-1')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The ticket did not move. Not permitted',
    )
    await waitFor(() =>
      expect(
        within(column('Build')).getByText('T-1', { selector: 'a' }),
      ).toBeInTheDocument(),
    )
  })

  it('has no handle for a person who cannot move tickets', async () => {
    held.manage = false
    board()
    await screen.findByText('Code review')
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('says what to do when there is no stage field', async () => {
    vi.mocked(getTicketSchema).mockResolvedValue({
      filterable: [],
      sections: [],
    })
    vi.mocked(listAllTickets).mockResolvedValue([ticket({ short_id: 'T-3' })])
    board()
    expect(await screen.findByText(/add a blueprint/)).toBeInTheDocument()
  })
})
