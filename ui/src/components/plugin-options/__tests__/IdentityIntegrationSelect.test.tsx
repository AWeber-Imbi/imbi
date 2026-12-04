import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'
import type { Integration } from '@/types'

import { IdentityIntegrationSelect } from '../IdentityIntegrationSelect'

const integration = (slug: string, identity: boolean) =>
  ({
    capabilities: identity ? { identity: { enabled: true } } : {},
    name: slug.toUpperCase(),
    slug,
  }) as unknown as Integration

const integrations = [
  integration('aws-idc', true),
  integration('logzio', false),
  integration('self', true),
]

describe('IdentityIntegrationSelect', () => {
  beforeEach(() => {
    // jsdom has no pointer capture or scrollIntoView; Radix Select needs them.
    Element.prototype.hasPointerCapture = vi.fn(() => false) as never
    Element.prototype.setPointerCapture = vi.fn() as never
    Element.prototype.releasePointerCapture = vi.fn() as never
    Element.prototype.scrollIntoView = vi.fn() as never
  })

  it('lists only other Integrations with identity enabled', async () => {
    render(
      <IdentityIntegrationSelect
        excludeSlug="self"
        integrations={integrations}
        label="Identity"
        onChange={vi.fn()}
        value={null}
      />,
    )
    await userEvent.click(screen.getByRole('combobox', { name: 'Identity' }))
    const names = (await screen.findAllByRole('option')).map(
      (o) => o.textContent,
    )
    expect(names).toEqual(['Same Integration (default)', 'AWS-IDC'])
  })

  it('sends the slug, and null for the default', async () => {
    const onChange = vi.fn()
    const { rerender } = render(
      <IdentityIntegrationSelect
        integrations={integrations}
        label="Identity"
        onChange={onChange}
        value={null}
      />,
    )
    await userEvent.click(screen.getByRole('combobox', { name: 'Identity' }))
    await userEvent.click(
      await screen.findByRole('option', { name: 'AWS-IDC' }),
    )
    expect(onChange).toHaveBeenLastCalledWith('aws-idc')

    rerender(
      <IdentityIntegrationSelect
        integrations={integrations}
        label="Identity"
        onChange={onChange}
        value="aws-idc"
      />,
    )
    await userEvent.click(screen.getByRole('combobox', { name: 'Identity' }))
    await userEvent.click(
      await screen.findByRole('option', { name: 'Same Integration (default)' }),
    )
    expect(onChange).toHaveBeenLastCalledWith(null)
  })
})
