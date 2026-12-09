import { Route, Routes } from 'react-router-dom'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { EgressDestination } from '@/types'

import { parsePorts } from '../egress-destinations/ports'
import { EgressDestinationManagement } from '../EgressDestinationManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createEgressDestination: vi.fn(),
  deleteEgressDestination: vi.fn(),
  getEgressSyncStatus: vi.fn(),
  listEgressDestinationChanges: vi.fn(),
  listEgressDestinations: vi.fn(),
  updateEgressDestination: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    organizations: [{ name: 'Acme', slug: 'acme' }],
    selectedOrganization: { slug: 'acme' },
  }),
}))

const auth = vi.hoisted(() => ({
  user: {
    is_admin: false,
    organizations: [
      {
        organization_slug: 'acme',
        permissions: ['egress_destination:read', 'egress_destination:write'],
      },
    ],
    permissions: [],
  },
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }))

const NOW = new Date().toISOString()

function destination(
  overrides: Partial<EgressDestination> = {},
): EgressDestination {
  return {
    agents: [],
    applied_generation: 2,
    cidrs: ['10.20.0.0/16'],
    created_at: NOW,
    description: null,
    generation: 2,
    global: false,
    hostnames: [],
    name: 'Main Postgres',
    pending: false,
    ports: [{ port: 5432, protocol: 'TCP' }],
    slug: 'pg-main',
    updated_at: NOW,
    ...overrides,
  }
}

const mountAt = (path: string) => {
  window.history.pushState({}, '', path)
  render(
    <Routes>
      <Route
        element={<EgressDestinationManagement />}
        path="/agents/:section?/:slug?/:action?"
      />
    </Routes>,
  )
}

describe('EgressDestinationManagement', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.user.is_admin = false
    auth.user.organizations[0].permissions = [
      'egress_destination:read',
      'egress_destination:write',
    ]
    vi.mocked(endpoints.getEgressSyncStatus).mockResolvedValue({
      synced_at: NOW,
      synced_by: 'pool-general',
    })
    vi.mocked(endpoints.listEgressDestinationChanges).mockResolvedValue([])
  })

  it('lists destinations with the pending state', async () => {
    auth.user.is_admin = true
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([
      destination(),
      destination({
        applied_generation: 1,
        generation: 2,
        global: true,
        name: 'DNS',
        pending: true,
        ports: [{ port: 53, protocol: 'UDP' }],
        slug: 'dns',
      }),
    ])
    mountAt('/agents/egress')
    expect(await screen.findByText('Main Postgres')).toBeInTheDocument()
    expect(endpoints.listEgressDestinations).toHaveBeenCalledWith(
      'acme',
      expect.anything(),
    )
    expect(screen.getByText('pending')).not.toHaveAttribute('title')
    expect(screen.getAllByText('pending')).toHaveLength(1)
    expect(screen.getByText('53/UDP')).toBeInTheDocument()
    expect(screen.getByText('global')).toBeInTheDocument()
    expect(await screen.findByText(/Last sync:/)).not.toHaveTextContent('never')
  })

  it('hides the sync time and the create button from a reader', async () => {
    auth.user.organizations[0].permissions = ['egress_destination:read']
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([
      destination(),
    ])
    mountAt('/agents/egress')
    expect(await screen.findByText('Main Postgres')).toBeInTheDocument()
    expect(screen.queryByText(/Last sync:/)).not.toBeInTheDocument()
    expect(endpoints.getEgressSyncStatus).not.toHaveBeenCalled()
    expect(
      screen.queryByRole('button', { name: /New destination/ }),
    ).not.toBeInTheDocument()
  })

  describe('the table', () => {
    beforeEach(() => {
      vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([
        destination(),
        destination({
          applied_generation: 1,
          global: true,
          name: 'DNS',
          pending: true,
          slug: 'dns',
        }),
      ])
    })
    const pick = async (label: string, option: string) => {
      await screen.findByText('Main Postgres')
      fireEvent.click(
        screen.getByRole('button', { name: `Filter by ${label}` }),
      )
      fireEvent.click(
        within(await screen.findByRole('dialog')).getByText(option),
      )
      await waitFor(() =>
        expect(screen.queryByText('Main Postgres')).not.toBeInTheDocument(),
      )
      expect(screen.getByText('DNS')).toBeInTheDocument()
    }

    it('filters by scope from the header', async () => {
      mountAt('/agents/egress')
      await pick('Scope', 'Global')
    })

    it('filters by sync state from the header', async () => {
      mountAt('/agents/egress')
      await pick('Sync state', 'Pending')
    })

    it('sorts by destination', async () => {
      mountAt('/agents/egress')
      await screen.findByText('Main Postgres')
      fireEvent.click(screen.getByRole('button', { name: /^Destination/ }))
      await waitFor(() =>
        expect(screen.getAllByRole('row')[1]).toHaveTextContent('DNS'),
      )
    })

    it('hides a column from the column picker', async () => {
      mountAt('/agents/egress')
      await screen.findByText('Main Postgres')
      fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
        button: 0,
        ctrlKey: false,
      })
      fireEvent.click(
        await screen.findByRole('menuitemcheckbox', { name: 'Ports' }),
      )
      expect(localStorage.setItem).toHaveBeenCalledWith(
        'columns.settings-egress',
        '["ports"]',
      )
    })
  })

  it('creates a destination', async () => {
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([])
    vi.mocked(endpoints.createEgressDestination).mockResolvedValue(
      destination(),
    )
    mountAt('/agents/egress/new')
    fireEvent.change(await screen.findByLabelText(/^Name/), {
      target: { value: 'Main Postgres' },
    })
    fireEvent.change(screen.getByLabelText(/^CIDRs/), {
      target: { value: '10.20.0.0/16\n10.30.0.0/24' },
    })
    fireEvent.change(screen.getByLabelText(/^Ports/), {
      target: { value: '5432, 53/udp' },
    })
    fireEvent.click(screen.getByRole('button', { name: /Create Destination/ }))
    await waitFor(() =>
      expect(endpoints.createEgressDestination).toHaveBeenCalledWith('acme', {
        cidrs: ['10.20.0.0/16', '10.30.0.0/24'],
        description: null,
        global: false,
        hostnames: [],
        name: 'Main Postgres',
        ports: [
          { port: 5432, protocol: 'TCP' },
          { port: 53, protocol: 'UDP' },
        ],
        slug: 'main-postgres',
      }),
    )
  })

  it('shows host names in the CIDRs column', async () => {
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([
      destination({
        cidrs: [],
        hostnames: ['git.example.com', 'zoekt.example.com'],
        ports: [{ port: 443, protocol: 'TCP' }],
      }),
    ])
    mountAt('/agents/egress')
    expect(
      await screen.findByText('git.example.com, zoekt.example.com'),
    ).toBeInTheDocument()
  })

  it('creates a host name destination on 443/TCP', async () => {
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([])
    vi.mocked(endpoints.createEgressDestination).mockResolvedValue(
      destination(),
    )
    mountAt('/agents/egress/new')
    fireEvent.change(await screen.findByLabelText(/^Name/), {
      target: { value: 'Git' },
    })
    fireEvent.click(screen.getByRole('radio', { name: 'Host names' }))
    expect(screen.queryByLabelText(/^CIDRs/)).not.toBeInTheDocument()
    const ports = screen.getByLabelText(/^Ports/)
    expect(ports).toBeDisabled()
    expect(ports).toHaveValue('443/TCP')
    fireEvent.change(screen.getByLabelText(/^Host names/), {
      target: { value: 'Git.Example.com\nzoekt.example.com' },
    })
    fireEvent.click(screen.getByRole('button', { name: /Create Destination/ }))
    await waitFor(() =>
      expect(endpoints.createEgressDestination).toHaveBeenCalledWith('acme', {
        cidrs: [],
        description: null,
        global: false,
        hostnames: ['git.example.com', 'zoekt.example.com'],
        name: 'Git',
        ports: [{ port: 443, protocol: 'TCP' }],
        slug: 'git',
      }),
    )
  })

  it.each([
    ['', 'Add at least one host name'],
    [
      Array.from({ length: 26 }, (_, i) => `h${i}.example.com`).join('\n'),
      'Add at most 25 host names',
    ],
  ])('refuses host names %j', async (value, message) => {
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([])
    mountAt('/agents/egress/new')
    fireEvent.change(await screen.findByLabelText(/^Name/), {
      target: { value: 'Git' },
    })
    fireEvent.click(screen.getByRole('radio', { name: 'Host names' }))
    fireEvent.change(screen.getByLabelText(/^Host names/), {
      target: { value },
    })
    fireEvent.click(screen.getByRole('button', { name: /Create Destination/ }))
    expect(await screen.findByText(message)).toBeInTheDocument()
    expect(endpoints.createEgressDestination).not.toHaveBeenCalled()
  })

  it('shows the API message when it refuses a host name', async () => {
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([])
    vi.mocked(endpoints.createEgressDestination).mockRejectedValue(
      new ApiError(422, 'Unprocessable Entity', {
        detail: [
          {
            loc: ['body', 'hostnames'],
            msg: 'Value error, 10.0.0.1 is an IP address',
            type: 'value_error',
          },
        ],
      }),
    )
    mountAt('/agents/egress/new')
    fireEvent.change(await screen.findByLabelText(/^Name/), {
      target: { value: 'Git' },
    })
    fireEvent.click(screen.getByRole('radio', { name: 'Host names' }))
    fireEvent.change(screen.getByLabelText(/^Host names/), {
      target: { value: '10.0.0.1' },
    })
    fireEvent.click(screen.getByRole('button', { name: /Create Destination/ }))
    expect(
      await screen.findByText('Value error, 10.0.0.1 is an IP address'),
    ).toBeInTheDocument()
  })

  it('opens a host name destination in its kind', async () => {
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([
      destination({
        cidrs: [],
        hostnames: ['git.example.com'],
        ports: [{ port: 443, protocol: 'TCP' }],
      }),
    ])
    mountAt('/agents/egress/pg-main/edit')
    expect(await screen.findByLabelText(/^Host names/)).toHaveValue(
      'git.example.com',
    )
    expect(screen.getByRole('radio', { name: 'CIDRs' })).toBeDisabled()
  })

  it('shows the API error on save', async () => {
    vi.mocked(endpoints.listEgressDestinations).mockResolvedValue([
      destination(),
    ])
    vi.mocked(endpoints.updateEgressDestination).mockRejectedValue(
      new Error('CIDR 8.8.8.0/24 is not internal'),
    )
    mountAt('/agents/egress/pg-main/edit')
    fireEvent.click(await screen.findByRole('button', { name: /Save/ }))
    expect(
      await screen.findByText('Failed to save the destination'),
    ).toBeInTheDocument()
    expect(endpoints.updateEgressDestination).toHaveBeenCalledWith(
      'acme',
      'pg-main',
      expect.objectContaining({ cidrs: ['10.20.0.0/16'] }),
    )
  })

  it('parses ports', () => {
    expect(parsePorts('443 53/udp,8080/TCP')).toEqual([
      { port: 443, protocol: 'TCP' },
      { port: 53, protocol: 'UDP' },
      { port: 8080, protocol: 'TCP' },
    ])
    expect(parsePorts('70000')).toBeNull()
    expect(parsePorts('443/icmp')).toBeNull()
  })
})
