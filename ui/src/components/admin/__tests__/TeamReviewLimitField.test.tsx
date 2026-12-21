import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { TeamReviewLimitField } from '@/components/admin/teams/TeamReviewLimitField'
import { render, screen } from '@/test/utils'

const endpoints = vi.hoisted(() => ({
  getTeamReviewLimit: vi.fn(),
  setTeamReviewLimit: vi.fn(),
}))
vi.mock('@/api/endpoints', async (original) => ({
  ...(await original<typeof import('@/api/endpoints')>()),
  ...endpoints,
}))
vi.mock('@/hooks/useHasPermission', () => ({ useHasPermission: () => true }))

describe('TeamReviewLimitField', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    endpoints.getTeamReviewLimit.mockResolvedValue({
      review_limit: null,
      waiting: 3,
    })
  })

  it('sets a limit, shows a full queue, and clears it', async () => {
    endpoints.setTeamReviewLimit.mockImplementation((_o, _t, limit) =>
      Promise.resolve({ review_limit: limit, waiting: 3 }),
    )
    const user = userEvent.setup()
    render(<TeamReviewLimitField orgSlug="acme" teamSlug="platform" />)
    const field = await screen.findByLabelText('Review limit')
    expect(screen.getByText(/3 waiting/)).toBeVisible()
    await user.type(field, '3')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(endpoints.setTeamReviewLimit).toHaveBeenLastCalledWith(
      'acme',
      'platform',
      3,
    )
    expect(await screen.findByText(/The queue is full/)).toBeVisible()
    await user.clear(field)
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(endpoints.setTeamReviewLimit).toHaveBeenLastCalledWith(
      'acme',
      'platform',
      null,
    )
  })
})
