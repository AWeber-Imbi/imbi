import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { AuditTab } from '../AuditTab'
import { BindingsTab } from '../BindingsTab'
import { GrantsTab } from '../GrantsTab'
import { ProvidersTab } from '../ProvidersTab'
import { ResolutionsTab } from '../ResolutionsTab'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getProjectsSlim: vi.fn(async () => []),
  listAgents: vi.fn(async () => [
    { id: 'a1', name: 'Alpha' },
    { id: 'a2', name: 'Beta' },
  ]),
  listSecretAuditEvents: vi.fn(),
  listSecretBindings: vi.fn(),
  listSecretGrants: vi.fn(),
  listSecretProviders: vi.fn(),
  listSecretProviderTypes: vi.fn(async () => [
    { label: 'Vault', type: 'vault' },
    { label: 'AWS', type: 'aws' },
  ]),
  listSecretResolutions: vi.fn(),
  listWorkflows: vi.fn(async () => [
    { id: 'w1', name: 'Wf one' },
    { id: 'w2', name: 'Wf two' },
  ]),
}))

const provider = (id: string, name: string, extra: object) => ({
  capabilities: ['health_check'],
  config: {},
  enabled: true,
  health_checked_at: null,
  health_status: null,
  id,
  name,
  type: 'vault',
  ...extra,
})
const binding = (id: string, reference: string, extra: object) => ({
  allowed_delivery_modes: ['stdin'],
  allowed_delivery_targets: [],
  allowed_fields: [],
  credential_class: 'static',
  enabled: true,
  id,
  locator: {},
  max_ttl_seconds: 60,
  provider_id: 'p1',
  reference,
  ...extra,
})
const grant = (id: string, extra: object) => ({
  agent_ids: [],
  binding_ids: [],
  delivery_modes: ['stdin'],
  enabled: true,
  id,
  max_ttl_seconds: 60,
  project_ids: [],
  purposes: ['deploy'],
  workflow_ids: [],
  ...extra,
})
const resolution = (id: string, reference: string, extra: object) => ({
  agent_id: 'agent-x',
  created_at: '2026-12-01T00:00:00Z',
  delivery_mode: 'stdin',
  expires_at: '2026-12-02T00:00:00Z',
  id,
  materialization_count: 0,
  materialization_limit: 1,
  provider_lease: { revocation_state: 'not_applicable' },
  purpose: 'deploy',
  reference,
  state: 'active',
  ...extra,
})
const event = (id: string, type: string, extra: object) => ({
  actor: 'ana',
  at: '2026-12-01T00:00:00Z',
  event_id: id,
  purpose: 'deploy',
  result: 'allowed',
  type,
  ...extra,
})

const pick = async (label: string, option: string) => {
  fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
  fireEvent.click(within(await screen.findByRole('dialog')).getByText(option))
}

beforeEach(() => {
  vi.mocked(endpoints.listSecretProviders).mockResolvedValue([
    provider('p1', 'Main vault', { health_status: 'healthy' }),
    provider('p2', 'Cloud keys', { enabled: false, type: 'aws' }),
  ] as never)
  vi.mocked(endpoints.listSecretBindings).mockResolvedValue([
    binding('b1', 'secret://one', {}),
    binding('b2', 'secret://two', {
      credential_class: 'dynamic',
      enabled: false,
      provider_id: 'p2',
    }),
  ] as never)
  vi.mocked(endpoints.listSecretGrants).mockResolvedValue([
    grant('g1', {
      agent_ids: ['a1'],
      binding_ids: ['b1'],
      workflow_ids: ['w1'],
    }),
    grant('g2', {
      agent_ids: ['a2'],
      binding_ids: ['b2'],
      delivery_modes: ['environment'],
      enabled: false,
      purposes: ['audit'],
      workflow_ids: ['w2'],
    }),
  ] as never)
  vi.mocked(endpoints.listSecretResolutions).mockResolvedValue([
    resolution('r1', 'secret://one', {}),
    resolution('r2', 'secret://two', {
      agent_id: 'agent-y',
      delivery_mode: 'environment',
      provider_lease: { revocation_state: 'failed' },
      purpose: 'audit',
    }),
  ] as never)
  vi.mocked(endpoints.listSecretAuditEvents).mockResolvedValue([
    event('e1', 'resolve.one', {}),
    event('e2', 'resolve.two', { actor: 'bo', purpose: 'audit' }),
  ] as never)
})

describe('Providers table', () => {
  it.each([
    ['Type', 'AWS'],
    ['Health', 'Not tested'],
    ['Enabled', 'Disabled'],
  ])('filters by %s from the header', async (label, option) => {
    render(<ProvidersTab orgSlug="acme" />)
    await screen.findByText('Main vault')
    await pick(label, option)
    await waitFor(() =>
      expect(screen.queryByText('Main vault')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Cloud keys')).toBeInTheDocument()
  })

  it('sorts by name', async () => {
    render(<ProvidersTab orgSlug="acme" />)
    await screen.findByText('Main vault')
    fireEvent.click(screen.getByRole('button', { name: /^Name/ }))
    await waitFor(() =>
      expect(screen.getAllByRole('row')[1]).toHaveTextContent('Cloud keys'),
    )
  })

  it('hides a column from the column picker', async () => {
    render(<ProvidersTab orgSlug="acme" />)
    await screen.findByText('Main vault')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Health' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-secret-providers',
      '["health"]',
    )
  })
})

describe('Bindings table', () => {
  it.each([
    ['Provider', 'Cloud keys'],
    ['Class', 'dynamic'],
    ['Enabled', 'Disabled'],
  ])('filters by %s from the header', async (label, option) => {
    render(<BindingsTab orgSlug="acme" />)
    await screen.findByText('secret://one')
    await screen.findAllByText('Main vault')
    await pick(label, option)
    await waitFor(() =>
      expect(screen.queryByText('secret://one')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('secret://two')).toBeInTheDocument()
  })

  it('sorts by reference', async () => {
    render(<BindingsTab orgSlug="acme" />)
    await screen.findByText('secret://one')
    fireEvent.click(screen.getByRole('button', { name: /^Reference/ }))
    fireEvent.click(screen.getByRole('button', { name: /^Reference/ }))
    await waitFor(() =>
      expect(screen.getAllByRole('row')[1]).toHaveTextContent('secret://two'),
    )
  })
})

describe('Grants table', () => {
  it.each([
    ['Agent', 'Beta'],
    ['Workflow', 'Wf two'],
    ['Purpose', 'Audit'],
    ['Delivery', 'Environment'],
    ['Enabled', 'Disabled'],
  ])('filters by %s from the header', async (label, option) => {
    render(<GrantsTab orgSlug="acme" />)
    await screen.findByText('Alpha')
    await screen.findByText('Wf one')
    await pick(label, option)
    await waitFor(() => expect(screen.getAllByRole('row')).toHaveLength(2))
    expect(screen.getAllByRole('row')[1]).toHaveTextContent('Beta')
  })

  it('filters by binding from the header', async () => {
    render(<GrantsTab orgSlug="acme" />)
    await screen.findAllByText('secret://two')
    await pick('Binding', 'secret://two')
    await waitFor(() =>
      expect(screen.queryByText('Alpha')).not.toBeInTheDocument(),
    )
  })

  it('sorts by agents', async () => {
    render(<GrantsTab orgSlug="acme" />)
    await screen.findByText('Alpha')
    fireEvent.click(screen.getByRole('button', { name: /^Agents/ }))
    fireEvent.click(screen.getByRole('button', { name: /^Agents/ }))
    await waitFor(() =>
      expect(screen.getAllByRole('row')[1]).toHaveTextContent('Beta'),
    )
  })
})

describe('Resolutions table', () => {
  it.each([
    ['Purpose', 'audit'],
    ['Agent', 'agent-y'],
    ['Delivery', 'environment'],
    ['Lease', 'failed'],
  ])('filters by %s from the header', async (label, option) => {
    render(<ResolutionsTab orgSlug="acme" />)
    await screen.findByText('secret://one')
    await pick(label, option)
    await waitFor(() =>
      expect(screen.queryByText('secret://one')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('secret://two')).toBeInTheDocument()
  })

  it('sorts by reference', async () => {
    render(<ResolutionsTab orgSlug="acme" />)
    await screen.findByText('secret://one')
    fireEvent.click(screen.getByRole('button', { name: /^Reference/ }))
    fireEvent.click(screen.getByRole('button', { name: /^Reference/ }))
    await waitFor(() =>
      expect(screen.getAllByRole('row')[1]).toHaveTextContent('secret://two'),
    )
  })
})

describe('Audit table', () => {
  it.each([
    ['Actor', 'bo'],
    ['Purpose', 'audit'],
  ])('filters by %s from the header', async (label, option) => {
    render(<AuditTab orgSlug="acme" />)
    await screen.findByText('resolve.one')
    await pick(label, option)
    await waitFor(() =>
      expect(screen.queryByText('resolve.one')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('resolve.two')).toBeInTheDocument()
  })

  it('sorts by event', async () => {
    render(<AuditTab orgSlug="acme" />)
    await screen.findByText('resolve.one')
    fireEvent.click(screen.getByRole('button', { name: /^Event/ }))
    fireEvent.click(screen.getByRole('button', { name: /^Event/ }))
    await waitFor(() =>
      expect(screen.getAllByRole('row')[1]).toHaveTextContent('resolve.two'),
    )
  })
})
