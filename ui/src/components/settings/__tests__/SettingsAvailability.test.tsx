import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { parseAvailability } from '@/lib/availability'
import { render, screen } from '@/test/utils'

import { SettingsAvailability } from '../SettingsAvailability'

const pref = vi.hoisted(() => ({
  isLoaded: true,
  update: vi.fn(),
}))
vi.mock('@/hooks/usePreference', () => ({
  usePreference: () => ({
    isLoaded: pref.isLoaded,
    update: pref.update,
    value: parseAvailability({ timezone: 'UTC' }),
  }),
}))

describe('SettingsAvailability', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    pref.isLoaded = true
  })

  it('cannot be edited before the stored value is read', () => {
    pref.isLoaded = false
    render(<SettingsAvailability />)
    expect(screen.getByLabelText('Time zone')).toBeDisabled()
  })

  it('cannot be edited while a save runs', async () => {
    let finish = () => {}
    pref.update.mockReturnValue(
      new Promise<void>((resolve) => {
        finish = resolve
      }),
    )
    const user = userEvent.setup()
    render(<SettingsAvailability />)
    const zone = screen.getByLabelText('Time zone')
    await user.clear(zone)
    await user.type(zone, 'Europe/Berlin')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(zone).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled()
    finish()
    expect(await screen.findByDisplayValue('UTC')).toBeEnabled()
  })
})
