import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'

import { Breadcrumb } from '../Breadcrumb'

vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, hasLogSources: true, isAdmin: true }),
}))

describe('Breadcrumb of a report', () => {
  it('shows "Reports › report" with the Reports menu', () => {
    window.history.pushState({}, '', '/reports/agent-usage')
    render(<Breadcrumb />)
    const nav = screen.getByRole('navigation', { name: 'Breadcrumb' })
    expect(nav).toHaveTextContent('Reports›Agent Usage')
    expect(screen.getByRole('button', { name: 'Reports' })).toBeInTheDocument()
  })
})

describe('Breadcrumb in a zone with no menu', () => {
  it('shows nothing without an entity', () => {
    window.history.pushState({}, '', '/dashboard')
    render(<Breadcrumb />)
    expect(screen.queryByRole('navigation')).not.toBeInTheDocument()
  })
})
