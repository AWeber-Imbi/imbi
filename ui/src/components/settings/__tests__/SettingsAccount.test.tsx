import { describe, expect, it, vi } from 'vitest'

import { updateCurrentUserDisplayName } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { SettingsAccount } from '../SettingsAccount'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  updateCurrentUserDisplayName: vi.fn().mockResolvedValue(undefined),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: { display_name: 'Old Name', email: 'ann@example.com' },
  }),
}))

describe('SettingsAccount', () => {
  it('saves the display name through PATCH /users/me', async () => {
    render(<SettingsAccount />)
    fireEvent.click(screen.getByText('Old Name'))
    const input = screen.getByDisplayValue('Old Name')
    fireEvent.change(input, { target: { value: ' Ann ' } })
    fireEvent.keyDown(input, { key: 'Enter' })

    await waitFor(() =>
      expect(vi.mocked(updateCurrentUserDisplayName).mock.calls[0][0]).toBe(
        'Ann',
      ),
    )
  })

  it('has no controls that save nothing', () => {
    render(<SettingsAccount />)
    expect(screen.queryByRole('switch')).toBeNull()
  })
})
