import { describe, expect, it, vi } from 'vitest'

import { listIntegrations, listPluginPackages } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { PluginPackage } from '@/types'

import { PluginsManagement } from '../PluginsManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  listIntegrations: vi.fn(),
  listPluginPackages: vi.fn(),
  setPluginPackageEnabled: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const plugin = (
  slug: string,
  name: string,
  enabled: boolean,
  kinds: string[],
): PluginPackage =>
  ({
    capabilities: kinds.map((kind) => ({ kind, label: kind })),
    enabled,
    name,
    package_name: slug,
    package_version: '1.0.0',
    slug,
  }) as unknown as PluginPackage

function renderPlugins() {
  vi.mocked(listPluginPackages).mockResolvedValue([
    plugin('sentry', 'Sentry', true, ['errors']),
    plugin('github', 'GitHub', false, ['identity']),
  ])
  vi.mocked(listIntegrations).mockResolvedValue([
    { plugin: 'sentry' },
    { plugin: 'sentry' },
  ] as never)
  return render(<PluginsManagement />)
}

const names = () =>
  screen
    .getAllByRole('row')
    .slice(1)
    .map((r) => within(r).getAllByRole('cell')[0].textContent)

describe('PluginsManagement', () => {
  it.each([
    ['Status', 'disabled'],
    ['Capabilities', 'Sign-in / user identity'],
  ])('filters by %s from the header', async (label, option) => {
    renderPlugins()
    await screen.findByText('Sentry')
    fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
    fireEvent.click(within(await screen.findByRole('dialog')).getByText(option))
    await waitFor(() =>
      expect(screen.queryByText('Sentry')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('GitHub')).toBeInTheDocument()
  })

  it('keeps the server order until a header sorts', async () => {
    renderPlugins()
    await screen.findByText('Sentry')
    expect(names()[0]).toContain('Sentry')
    fireEvent.click(screen.getByRole('button', { name: /^Plugin/ }))
    await waitFor(() => expect(names()[0]).toContain('GitHub'))
    fireEvent.click(screen.getByRole('button', { name: /^Integrations/ }))
    await waitFor(() => expect(names()[0]).toContain('Sentry'))
  })

  it('hides a column from the column picker', async () => {
    renderPlugins()
    await screen.findByText('Sentry')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Capabilities' }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('columnheader', { name: /Capabilities/ }),
      ).not.toBeInTheDocument(),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-plugins',
      '["capabilities"]',
    )
  })

  it('keeps the enable switch', async () => {
    renderPlugins()
    expect(
      await screen.findByRole('switch', { name: 'Toggle GitHub' }),
    ).not.toBeChecked()
  })
})
