import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'

import { RolesEditor } from '../ticketAttributes'

const rows = (n: number) =>
  Array.from({ length: n }, (_, i) => ({
    email: `p${i}@example.com`,
    name: `role-${i}`,
  }))

describe('RolesEditor', () => {
  it('disables Add role at the limit and gives the reason', () => {
    render(<RolesEditor onChange={vi.fn()} people={[]} rows={rows(10)} />)
    const add = screen.getByRole('button', { name: /Add role/ })
    expect(add).toBeDisabled()
    expect(add).toHaveAccessibleDescription(
      'A ticket can have 10 roles at most.',
    )
    expect(add).not.toHaveAttribute('title')
  })

  it('enables Add role below the limit', () => {
    render(<RolesEditor onChange={vi.fn()} people={[]} rows={rows(1)} />)
    const add = screen.getByRole('button', { name: /Add role/ })
    expect(add).toBeEnabled()
    expect(add).not.toHaveAttribute('aria-describedby')
  })
})
