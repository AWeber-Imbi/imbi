import { beforeEach, describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'

import { ZonePage } from '../ZonePage'

const access = vi.hoisted(() => ({
  can: () => true,
  hasLogSources: false,
  isAdmin: false,
  logSourcesPending: false,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({ useNavAccess: () => access }))

describe('ZonePage gate', () => {
  beforeEach(() => {
    window.history.pushState({}, '', '/logs')
  })

  it('renders the page while the log sources load', () => {
    access.logSourcesPending = true
    render(<ZonePage>body</ZonePage>)
    expect(screen.getByText('body')).toBeInTheDocument()
    expect(window.location.pathname).toBe('/logs')
  })

  it('redirects when the log sources are confirmed absent', () => {
    access.logSourcesPending = false
    render(<ZonePage>body</ZonePage>)
    expect(window.location.pathname).toBe('/dashboard')
  })
})
