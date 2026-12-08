import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'

import { PageTabs } from '../ZonePage'

vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({
    can: () => false,
    hasLogSources: false,
    isAdmin: false,
  }),
}))

const TABS = [
  { id: 'graph', label: 'Graph', path: '/graph' },
  { gate: { admin: true }, id: 'query', label: 'Query', path: '/graph/query' },
]

describe('PageTabs', () => {
  it('shows no strip when the user can open only one tab', () => {
    render(<PageTabs active="graph" tabs={TABS} />)
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument()
  })

  it('shows the strip when two tabs are open to the user', () => {
    render(
      <PageTabs
        active="graph"
        tabs={[TABS[0], { ...TABS[1], gate: undefined }]}
      />,
    )
    expect(screen.getAllByRole('tab')).toHaveLength(2)
  })
})
