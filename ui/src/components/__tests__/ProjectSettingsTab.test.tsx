import { MemoryRouter } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import type {
  ArchiveProjectResponse,
  PluginAssignmentResponse,
  Project,
} from '@/types'

import { ProjectSettingsTab } from '../ProjectSettingsTab'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async () => {
  const actual =
    await vi.importActual<typeof import('@/api/endpoints')>('@/api/endpoints')
  return {
    ...actual,
    archiveProject: vi.fn(),
    deleteProject: vi.fn(),
    getTagFormats: vi.fn(),
    listLinkDefinitions: vi.fn(),
    listProjectPlugins: vi.fn(),
    unarchiveProject: vi.fn(),
  }
})

vi.mock('sonner', () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}))

// Isolate the archive card: the surrounding editor cards do their own
// data fetching and are irrelevant to the lifecycle-result behaviour.
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/EditLinksCard', () => ({ EditLinksCard: () => null }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/project/ProjectPluginsSection', () => ({
  ProjectPluginsSection: () => null,
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))
// Mutable so individual tests can vary admin status / permissions.
let mockAuthUser: { is_admin: boolean; permissions: string[] } = {
  is_admin: false,
  permissions: [],
}
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: mockAuthUser }),
}))
const mockPatch = vi.fn()
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useProjectPatch', () => ({
  useProjectPatch: () => ({
    patch: mockPatch,
    pendingPaths: new Set(),
    scheduleScoreRefresh: vi.fn(),
  }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useDeploymentResync', () => ({
  useProjectDeploymentResync: () => ({ isPending: false, mutate: vi.fn() }),
}))

const ARCHIVED_PROJECT = {
  archived: true,
  id: 'p1',
  name: 'Demo',
  slug: 'demo',
  team: { name: 'Team', organization: { name: 'Acme', slug: 'acme' } },
} as Project

function renderTab(
  project: Project = ARCHIVED_PROJECT,
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ProjectSettingsTab project={project} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('ProjectSettingsTab delivery mode', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockPatch.mockResolvedValue(undefined)
    vi.mocked(endpoints.listLinkDefinitions).mockResolvedValue([])
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([])
  })

  it('defaults to "By project type" when the project has no setting', () => {
    const { getByRole } = renderTab()
    expect(getByRole('combobox', { name: 'Delivery' })).toHaveTextContent(
      'By project type',
    )
  })

  it('shows the saved setting and its description', () => {
    const { getByRole, getByText } = renderTab({
      ...ARCHIVED_PROJECT,
      delivery_mode: 'disabled',
    })
    expect(getByRole('combobox', { name: 'Delivery' })).toHaveTextContent(
      'Disabled',
    )
    expect(getByText(/Releases are managed outside Imbi/)).toBeInTheDocument()
  })

  it('patches /delivery_mode when another option is picked', async () => {
    const { findByRole, getByRole } = renderTab()
    fireEvent.click(getByRole('combobox', { name: 'Delivery' }))
    fireEvent.click(await findByRole('option', { name: 'Disabled' }))
    await waitFor(() => {
      expect(mockPatch).toHaveBeenCalledWith('/delivery_mode', 'disabled')
    })
  })
})

describe('ProjectSettingsTab version formats', () => {
  const typeFormat = { label: 'PT', pattern: 'pt-.*' }

  beforeEach(() => {
    vi.clearAllMocks()
    mockPatch.mockResolvedValue(undefined)
    vi.mocked(endpoints.getTagFormats).mockResolvedValue([typeFormat])
    vi.mocked(endpoints.listLinkDefinitions).mockResolvedValue([])
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([])
  })

  it('shows the inherited formats from the API', async () => {
    const { findByText } = renderTab()
    expect(await findByText('pt-.*')).toBeInTheDocument()
    expect(endpoints.getTagFormats).toHaveBeenCalledWith(
      'acme',
      'p1',
      expect.anything(),
      true,
    )
  })

  it('patches /tag_formats seeded from the inherited set on override', async () => {
    const { findByText, getByRole } = renderTab()
    await findByText('pt-.*')
    fireEvent.click(
      getByRole('switch', { name: 'Override inherited version formats' }),
    )
    await waitFor(() => {
      expect(mockPatch).toHaveBeenCalledWith('/tag_formats', [
        expect.objectContaining(typeFormat),
      ])
    })
  })

  it('keeps the override draft open when the last format is disabled', async () => {
    const { findByRole, findByText, getByRole, getByText } = renderTab()
    await findByText('pt-.*')
    fireEvent.click(
      getByRole('switch', { name: 'Override inherited version formats' }),
    )
    fireEvent.click(await findByRole('switch', { name: 'Disable PT' }))
    await waitFor(() => {
      expect(mockPatch).toHaveBeenLastCalledWith('/tag_formats', [])
    })
    // The disabled custom format stays in the draft, and the empty list
    // it saves inherits.
    expect(getByRole('switch', { name: 'Enable PT' })).toBeInTheDocument()
    expect(getByText('Using defaults')).toBeInTheDocument()
  })

  it('restores the inherited state after a rejected save', async () => {
    mockPatch.mockRejectedValue(new Error('nope'))
    const { findByText, getByRole } = renderTab()
    await findByText('pt-.*')
    const name = { name: 'Override inherited version formats' }
    fireEvent.click(getByRole('switch', name))
    await waitFor(() => {
      expect(getByRole('switch', name)).not.toBeChecked()
    })
  })

  it('does not claim an override that has no enabled format', async () => {
    vi.mocked(endpoints.getTagFormats).mockResolvedValue([])
    const { findByText, getByRole, getByText, queryByText } = renderTab()
    await findByText(/Neither the project types/)
    fireEvent.click(
      getByRole('switch', { name: 'Override inherited version formats' }),
    )
    expect(await findByText(/No format is enabled/)).toBeInTheDocument()
    expect(getByText('Using defaults')).toBeInTheDocument()
    expect(queryByText('Overriding defaults')).not.toBeInTheDocument()
  })

  it('does not claim an empty policy when the lookup fails', async () => {
    vi.mocked(endpoints.getTagFormats).mockRejectedValue(new Error('down'))
    const { findByText, getByRole, queryByText } = renderTab()
    expect(
      await findByText('The inherited version formats are not available.'),
    ).toBeInTheDocument()
    expect(queryByText(/Neither the project types/)).not.toBeInTheDocument()
    expect(
      getByRole('switch', { name: 'Override inherited version formats' }),
    ).toBeDisabled()
  })
})

describe('ProjectSettingsTab archive lifecycle results', () => {
  let toast: {
    error: ReturnType<typeof vi.fn>
    success: ReturnType<typeof vi.fn>
  }

  beforeEach(async () => {
    vi.clearAllMocks()
    mockAuthUser = { is_admin: false, permissions: [] }
    vi.mocked(endpoints.listLinkDefinitions).mockResolvedValue([])
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([])
    toast = (await import('sonner')).toast as unknown as typeof toast
  })

  it('surfaces a failed lifecycle result as an error toast', async () => {
    vi.mocked(endpoints.unarchiveProject).mockResolvedValue({
      ...ARCHIVED_PROJECT,
      lifecycle_results: [
        {
          artifacts: {},
          message: "404 Not Found for '/repos/archives/demo'",
          plugin_id: 'pi-1',
          plugin_slug: 'github-lifecycle-ec',
          status: 'failed',
        },
      ],
    } as ArchiveProjectResponse)

    const { getByRole } = renderTab()
    fireEvent.click(getByRole('button', { name: 'Restore project' }))

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledTimes(1)
    })
    expect(toast.error.mock.calls[0][0]).toContain('1 integration failed')
    expect(toast.success).not.toHaveBeenCalled()
  })

  it('shows a plain success toast when no lifecycle plugin fails', async () => {
    vi.mocked(endpoints.unarchiveProject).mockResolvedValue({
      ...ARCHIVED_PROJECT,
      lifecycle_results: [
        {
          artifacts: {},
          message: 'Unarchived archives/demo',
          plugin_id: 'pi-1',
          plugin_slug: 'github-lifecycle-ec',
          status: 'ok',
        },
      ],
    } as ArchiveProjectResponse)

    const { getByRole } = renderTab()
    fireEvent.click(getByRole('button', { name: 'Restore project' }))

    await waitFor(() => {
      expect(toast.success).toHaveBeenCalledWith('Project restored')
    })
    expect(toast.error).not.toHaveBeenCalled()
  })
})

describe('ProjectSettingsTab delete flow', () => {
  let toast: {
    error: ReturnType<typeof vi.fn>
    success: ReturnType<typeof vi.fn>
    warning: ReturnType<typeof vi.fn>
  }

  const LIFECYCLE_PLUGIN = {
    default: true,
    label: 'GitHub',
    options: {},
    plugin_id: 'lc-1',
    plugin_slug: 'github-lifecycle',
    plugin_type: 'lifecycle',
    source: 'project',
  } as PluginAssignmentResponse

  beforeEach(async () => {
    vi.clearAllMocks()
    mockAuthUser = { is_admin: false, permissions: [] }
    vi.mocked(endpoints.listLinkDefinitions).mockResolvedValue([])
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([])
    toast = (await import('sonner')).toast as unknown as typeof toast
  })

  it('omits the "Also delete repository" checkbox without a lifecycle plugin', async () => {
    // No lifecycle plugins → checkbox is suppressed because there is
    // no remote for the operator to keep behind.
    const { findByRole, queryByLabelText } = renderTab()
    fireEvent.click(await findByRole('button', { name: 'Delete Project' }))
    expect(queryByLabelText(/Also delete the associated repository/)).toBeNull()
  })

  it('passes deleteRepository=true by default when checkbox is present', async () => {
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([
      LIFECYCLE_PLUGIN,
    ])
    vi.mocked(endpoints.deleteProject).mockResolvedValue({
      lifecycle_results: [],
    })

    const { findByPlaceholderText, findByRole } = renderTab()
    fireEvent.click(await findByRole('button', { name: 'Delete Project' }))
    fireEvent.change(await findByPlaceholderText('demo'), {
      target: { value: 'demo' },
    })
    fireEvent.click(await findByRole('button', { name: 'Confirm Delete' }))

    await waitFor(() => {
      expect(endpoints.deleteProject).toHaveBeenCalledWith('acme', 'p1', {
        deleteRepository: true,
      })
    })
  })

  it('sends deleteRepository=false when the operator unchecks the box', async () => {
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([
      LIFECYCLE_PLUGIN,
    ])
    vi.mocked(endpoints.deleteProject).mockResolvedValue({
      lifecycle_results: [],
    })

    const { findAllByRole, findByPlaceholderText, findByRole } = renderTab()
    fireEvent.click(await findByRole('button', { name: 'Delete Project' }))
    // The Radix Checkbox renders as a button with role="checkbox".
    const checkboxes = await findAllByRole('checkbox')
    fireEvent.click(checkboxes[0])
    fireEvent.change(await findByPlaceholderText('demo'), {
      target: { value: 'demo' },
    })
    fireEvent.click(await findByRole('button', { name: 'Confirm Delete' }))

    await waitFor(() => {
      expect(endpoints.deleteProject).toHaveBeenCalledWith('acme', 'p1', {
        deleteRepository: false,
      })
    })
  })

  it('refreshes the projects queries, graph included, after a delete', async () => {
    vi.mocked(endpoints.deleteProject).mockResolvedValue({
      lifecycle_results: [],
    })
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const invalidate = vi.spyOn(client, 'invalidateQueries')

    const { findByPlaceholderText, findByRole } = renderTab(
      ARCHIVED_PROJECT,
      client,
    )
    fireEvent.click(await findByRole('button', { name: 'Delete Project' }))
    fireEvent.change(await findByPlaceholderText('demo'), {
      target: { value: 'demo' },
    })
    fireEvent.click(await findByRole('button', { name: 'Confirm Delete' }))

    await waitFor(() => {
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ['projects', 'acme'],
      })
    })
  })

  it('surfaces a failed lifecycle delete result as a warning toast', async () => {
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([
      LIFECYCLE_PLUGIN,
    ])
    vi.mocked(endpoints.deleteProject).mockResolvedValue({
      lifecycle_results: [
        {
          artifacts: {},
          message: '401 from GitHub',
          plugin_id: 'lc-1',
          plugin_slug: 'github-lifecycle',
          status: 'failed',
        },
      ],
    })

    const { findByPlaceholderText, findByRole } = renderTab()
    fireEvent.click(await findByRole('button', { name: 'Delete Project' }))
    fireEvent.change(await findByPlaceholderText('demo'), {
      target: { value: 'demo' },
    })
    fireEvent.click(await findByRole('button', { name: 'Confirm Delete' }))

    await waitFor(() => {
      expect(toast.warning).toHaveBeenCalledTimes(1)
    })
    expect(toast.warning.mock.calls[0][0]).toContain('1 integration failed')
  })
})
