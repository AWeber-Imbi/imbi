import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { ResetPasswordPage } from './ResetPasswordPage'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  confirmPasswordReset: vi.fn(),
}))

function fill(password: string, confirm: string) {
  fireEvent.change(screen.getByLabelText('New password'), {
    target: { value: password },
  })
  fireEvent.change(screen.getByLabelText('Confirm password'), {
    target: { value: confirm },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Set password' }))
}

function renderAt(url: string) {
  window.history.pushState({}, '', url)
  return render(<ResetPasswordPage />)
}

describe('ResetPasswordPage', () => {
  beforeEach(() => vi.clearAllMocks())

  it('sets the password and links to sign in', async () => {
    vi.mocked(endpoints.confirmPasswordReset).mockResolvedValue()
    renderAt('/reset-password?token=abc')
    fill('N3w-Passw0rd!', 'N3w-Passw0rd!')
    await waitFor(() =>
      expect(endpoints.confirmPasswordReset).toHaveBeenCalledWith(
        'abc',
        'N3w-Passw0rd!',
      ),
    )
    expect(
      await screen.findByRole('link', { name: 'Go to sign in' }),
    ).toHaveAttribute('href', '/login')
  })

  it('refuses two different passwords', () => {
    renderAt('/reset-password?token=abc')
    fill('N3w-Passw0rd!', 'other')
    expect(screen.getByRole('alert')).toHaveTextContent('not the same')
    expect(endpoints.confirmPasswordReset).not.toHaveBeenCalled()
  })

  it('shows the API error', async () => {
    vi.mocked(endpoints.confirmPasswordReset).mockRejectedValue(
      new ApiError(400, 'Bad Request', {
        detail: 'The reset link is not valid or has expired',
      }),
    )
    renderAt('/reset-password?token=abc')
    fill('N3w-Passw0rd!', 'N3w-Passw0rd!')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'not valid or has expired',
    )
  })

  it('needs a token', () => {
    renderAt('/reset-password')
    expect(screen.getByText(/has no token/)).toBeInTheDocument()
  })
})
