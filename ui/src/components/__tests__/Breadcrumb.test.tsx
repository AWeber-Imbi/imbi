import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'

import { Breadcrumb } from '../Breadcrumb'

vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, hasLogSources: true, isAdmin: true }),
}))

describe('Breadcrumb in a zone with no menu', () => {
  it('shows "Reports › report" with a plain Reports link', () => {
    window.history.pushState({}, '', '/reports/agent-usage')
    render(<Breadcrumb entity="Agent Usage" />)
    const nav = screen.getByRole('navigation', { name: 'Breadcrumb' })
    expect(nav).toHaveTextContent('Reports›Agent Usage')
    expect(screen.getByRole('link', { name: 'Reports' })).toHaveAttribute(
      'href',
      '/reports',
    )
  })

  it('shows nothing without an entity', () => {
    window.history.pushState({}, '', '/reports/agent-usage')
    render(<Breadcrumb />)
    expect(screen.queryByRole('navigation')).not.toBeInTheDocument()
  })
})
