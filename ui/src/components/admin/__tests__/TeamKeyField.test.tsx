import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { TeamKeyField } from '@/components/admin/teams/TeamKeyField'
import { render, screen } from '@/test/utils'

const endpoints = vi.hoisted(() => ({
  getTeamKey: vi.fn(),
  setTeamKey: vi.fn(),
}))
vi.mock('@/api/endpoints', async (original) => ({
  ...(await original<typeof import('@/api/endpoints')>()),
  ...endpoints,
}))
const allowed = vi.hoisted(() => ({ value: true }))
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: () => allowed.value,
}))

const show = () => render(<TeamKeyField orgSlug="acme" teamSlug="platform" />)

describe('TeamKeyField', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    allowed.value = true
    endpoints.getTeamKey.mockResolvedValue({ key: null, locked: false })
  })

  it('sets a key in upper case, and clears it', async () => {
    endpoints.setTeamKey.mockImplementation((_org, _team, key) =>
      Promise.resolve({ key, locked: false }),
    )
    const user = userEvent.setup()
    show()
    const field = await screen.findByLabelText('Ticket key')
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toBeDisabled()
    await user.type(field, 'plat')
    await user.click(save)
    expect(endpoints.setTeamKey).toHaveBeenLastCalledWith(
      'acme',
      'platform',
      'PLAT',
    )
    expect(await screen.findByDisplayValue('PLAT')).toBeVisible()
    await user.clear(field)
    await user.click(save)
    expect(endpoints.setTeamKey).toHaveBeenLastCalledWith(
      'acme',
      'platform',
      null,
    )
  })

  it('does not change a key that tickets use', async () => {
    endpoints.getTeamKey.mockResolvedValue({ key: 'PLAT', locked: true })
    show()
    expect(await screen.findByText('PLAT')).toBeVisible()
    expect(screen.getByText(/cannot change/)).toBeVisible()
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('only shows the key without team:update', async () => {
    allowed.value = false
    show()
    expect(await screen.findByText('—')).toBeVisible()
    expect(screen.queryByRole('textbox')).toBeNull()
  })
})
