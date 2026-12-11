import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { BlueprintFields } from '../ProjectAttributesSection'

describe('BlueprintFields', () => {
  it('renders a Markdown field as Markdown under its label', () => {
    render(
      <BlueprintFields
        patch={vi.fn()}
        pendingPaths={new Set()}
        readOnly
        sections={[
          {
            name: 'Base',
            properties: {
              notes: {
                contentMediaType: 'text/markdown',
                title: 'Notes',
                type: 'string',
              },
              summary: { title: 'Summary', type: 'string' },
            },
            slug: 'base',
          },
        ]}
        valueOf={(key) => (key === 'notes' ? '## Runbook\n\n- page' : '# x')}
      />,
    )
    expect(screen.getByRole('heading', { name: 'Runbook' })).toBeInTheDocument()
    expect(screen.getByText('page').tagName).toBe('LI')
    // A plain string still shows as the raw value.
    expect(screen.getByText('# x')).toBeInTheDocument()
  })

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

  it('puts the leading rows under General, not the first group', () => {
    render(
      <BlueprintFields
        groups={[{ label: 'Build & CI', slug: 'build' }]}
        leading={<p>Team row</p>}
        patch={vi.fn()}
        pendingPaths={new Set()}
        readOnly
        sections={[
          {
            name: 'Base',
            properties: {
              ci: { title: 'CI build result', type: 'string' },
              runner: {
                title: 'Runner',
                type: 'string',
                'x-ui': { group: 'build' },
              },
            },
            slug: 'base',
          },
        ]}
        valueOf={() => 'ok'}
      />,
    )
    const section = (name: string) =>
      screen.getByRole('heading', { level: 3, name }).closest('section')
    expect(
      screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent),
    ).toEqual(['General', 'Build & CI', 'Other'])
    expect(section('General')).toContainElement(screen.getByText('Team row'))
    expect(section('Build & CI')).toContainElement(screen.getByText('Runner'))
    expect(section('Build & CI')).not.toContainElement(
      screen.getByText('Team row'),
    )
    expect(section('Other')).toContainElement(
      screen.getByText('CI build result'),
    )
  })
})
