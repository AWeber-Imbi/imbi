import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'
import type { LinkDefinition } from '@/types'

import { LinkDefinitionForm } from './LinkDefinitionForm'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    organizations: [{ name: 'Acme', slug: 'acme' }],
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

const checkbox = (name: RegExp) => screen.getByRole('checkbox', { name })

describe('LinkDefinitionForm URL rules', () => {
  it('defaults a new definition to queries and https, no authorization', () => {
    const onSave = vi.fn()
    render(
      <LinkDefinitionForm
        linkDefinition={null}
        onCancel={vi.fn()}
        onSave={onSave}
      />,
    )
    expect(checkbox(/Allow query parameters/)).toBeChecked()
    expect(checkbox(/Allow authorization segment/)).not.toBeChecked()
    expect(checkbox(/Require HTTPS/)).toBeChecked()

    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: 'Grafana' },
    })
    fireEvent.click(checkbox(/Allow query parameters/))
    fireEvent.click(screen.getByRole('button', { name: /Save/ }))

    expect(onSave).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({
        allow_authorization: false,
        allow_query_parameters: false,
        require_https: true,
        slug: 'grafana',
      }),
    )
  })

  it('shows the stored rules of an existing definition', () => {
    const linkDefinition = {
      allow_authorization: true,
      allow_query_parameters: true,
      name: 'Grafana',
      organization: { name: 'Acme', slug: 'acme' },
      require_https: false,
      slug: 'grafana',
    } as LinkDefinition
    render(
      <LinkDefinitionForm
        linkDefinition={linkDefinition}
        onCancel={vi.fn()}
        onSave={vi.fn()}
      />,
    )
    expect(checkbox(/Allow query parameters/)).toBeChecked()
    expect(checkbox(/Allow authorization segment/)).toBeChecked()
    expect(checkbox(/Require HTTPS/)).not.toBeChecked()
    expect(screen.getByText(/rewrites existing project links/)).toBeVisible()
  })
})
