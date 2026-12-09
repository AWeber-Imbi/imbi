import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { MCPServer } from '@/types'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createMcpServer: vi.fn(),
  deleteMcpServer: vi.fn(),
  listMcpServers: vi.fn(),
  testMcpServer: vi.fn(),
  testMcpServerConfig: vi.fn(),
  updateMcpServer: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const sampleServer = (overrides: Partial<MCPServer> = {}): MCPServer => ({
  auth_type: 'oauth_client_credentials',
  created_at: '2026-01-01T00:00:00Z',
  description: 'Read-only GitHub access.',
  enabled: true,
  has_oauth_client_secret: true,
  has_static_value: false,
  id: 'srv-1',
  ignored_tools: [],
  name: 'GitHub',
  slug: 'github',
  status: 'healthy',
  timeout: 30,
  tools_discovered: 18,
  url: 'https://mcp.github.com/v1/stream',
  verify_ssl: true,
  ...overrides,
})

describe('McpServerManagement', () => {
  it('lists the servers of the organization with status', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listMcpServers).mockResolvedValue([sampleServer()])
    const { McpServerManagement } = await import('../McpServerManagement')
    render(<McpServerManagement />)

    await waitFor(() => expect(screen.getByText('GitHub')).toBeInTheDocument())
    expect(endpoints.listMcpServers).toHaveBeenCalledWith(
      'acme',
      expect.anything(),
    )
    expect(screen.getByText('Healthy')).toBeInTheDocument()
    expect(screen.getByText('mcp.github.com/v1/stream')).toBeInTheDocument()
    expect(
      screen.getByRole('switch', { name: /disable github/i }),
    ).toBeInTheDocument()
  })

  it('renders an empty state when no servers are configured', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listMcpServers).mockResolvedValue([])
    const { McpServerManagement } = await import('../McpServerManagement')
    render(<McpServerManagement />)

    await waitFor(() =>
      expect(screen.getByText('No MCP servers configured')).toBeInTheDocument(),
    )
  })

  it('reflects disabled servers in the status pill', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listMcpServers).mockResolvedValue([
      sampleServer({ enabled: false, status: 'healthy' }),
    ])
    const { McpServerManagement } = await import('../McpServerManagement')
    render(<McpServerManagement />)

    // "Disabled" also labels a filter chip (a <button>); scope to the
    // status pill, which is a <div>.
    await waitFor(() =>
      expect(
        screen.getByText('Disabled', { selector: 'div' }),
      ).toBeInTheDocument(),
    )
  })

  it.each([
    ['Auth', /No auth/],
    ['Status', /Unreachable/],
  ])('filters by the %s header facet', async (label, option) => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listMcpServers).mockResolvedValue([
      sampleServer(),
      sampleServer({
        auth_type: 'none',
        id: 'srv-2',
        name: 'Search',
        slug: 'search',
        status: 'unreachable',
      }),
    ])
    const { McpServerManagement } = await import('../McpServerManagement')
    render(<McpServerManagement />)
    await screen.findByText('Search')
    fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
    fireEvent.click(await screen.findByRole('checkbox', { name: option }))
    expect(screen.getByText('Search')).toBeInTheDocument()
    expect(screen.queryByText('GitHub')).not.toBeInTheDocument()
  })

  it('hides a column from the column picker', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listMcpServers).mockResolvedValue([sampleServer()])
    const { McpServerManagement } = await import('../McpServerManagement')
    render(<McpServerManagement />)
    await screen.findByText('GitHub')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Auth' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-mcp-servers',
      '["auth"]',
    )
  })
})
