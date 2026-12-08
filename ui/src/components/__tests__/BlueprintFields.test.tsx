import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { BlueprintFields } from '../ProjectAttributesSection'

describe('BlueprintFields', () => {
  it('lets a later section override a field, as the API does', () => {
    render(
      <BlueprintFields
        patch={vi.fn()}
        pendingPaths={new Set()}
        readOnly
        sections={[
          {
            name: 'Base',
            properties: { severity: { title: 'Old', type: 'string' } },
            slug: 'base',
          },
          {
            name: 'Incident',
            properties: { severity: { title: 'Severity', type: 'string' } },
            slug: 'incident',
          },
        ]}
        valueOf={() => 'sev1'}
      />,
    )
    expect(screen.getByText('Severity')).toBeInTheDocument()
    expect(screen.queryByText('Old')).toBeNull()
  })

  it('puts the groups in a two-column grid, leading rows first', () => {
    render(
      <BlueprintFields
        groups={[
          { label: 'General', slug: 'general' },
          { label: 'Code', slug: 'code' },
        ]}
        leading={<p>Team row</p>}
        patch={vi.fn()}
        pendingPaths={new Set()}
        readOnly
        sections={[
          {
            name: 'Base',
            properties: {
              framework: {
                title: 'Framework',
                type: 'string',
                'x-ui': { group: 'code' },
              },
            },
            slug: 'base',
          },
        ]}
        valueOf={() => 'flask'}
      />,
    )
    const headings = screen.getAllByRole('heading', { level: 3 })
    expect(headings.map((h) => h.textContent)).toEqual(['General', 'Code'])
    expect(headings[0].closest('section')).toContainElement(
      screen.getByText('Team row'),
    )
    expect(headings[1].closest('section')).toContainElement(
      screen.getByText('Framework'),
    )
    expect(headings[0].closest('section')?.parentElement).toHaveClass(
      'md:grid-cols-2',
    )
  })
})
