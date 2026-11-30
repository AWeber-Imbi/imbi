import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { id: 'org-1', name: 'Acme', slug: 'acme' },
  }),
}))

vi.mock('@/api/endpoints', () => ({
  createPrompt: vi.fn(),
  getPrompt: vi.fn(),
  listAIModels: vi.fn(),
  listPromptVersions: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { is_admin: true, permissions: [] } }),
}))

describe('ServicePromptTab', () => {
  // Load the component once, outside the 5 s test timeout. On CI the
  // cold import of the CodeMirror prompt editor takes longer than that.
  beforeAll(async () => {
    await import('../ServicePromptTab')
  }, 60_000)

  beforeEach(async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listAIModels).mockResolvedValue([])
    vi.mocked(endpoints.getPrompt).mockRejectedValue(
      new ApiError(404, 'Not Found', { detail: 'Prompt not found' }),
    )
  })

  it('offers to create the assistant prompt when it is missing', async () => {
    const endpoints = await import('@/api/endpoints')
    const { ServicePromptTab } = await import('../ServicePromptTab')
    render(<ServicePromptTab label="Assistant" service="imbi-assistant" />)

    await waitFor(() =>
      expect(
        screen.getByText('The assistant prompt is not in the CMS yet'),
      ).toBeInTheDocument(),
    )
    expect(
      screen.getByText(/its configured prompt reference points at/),
    ).toBeInTheDocument()
    expect(endpoints.getPrompt).toHaveBeenCalledWith(
      'imbi-assistant',
      'system',
      expect.anything(),
      null,
    )
  })

  it('edits another prompt of a service', async () => {
    const endpoints = await import('@/api/endpoints')
    const { ServicePromptTab } = await import('../ServicePromptTab')
    render(
      <ServicePromptTab
        label="Workflow description"
        note="Every organization uses this prompt."
        service="imbi-api"
        slug="workflow-description"
      />,
    )

    await waitFor(() =>
      expect(
        screen.getByText(
          'The workflow description prompt is not in the CMS yet',
        ),
      ).toBeInTheDocument(),
    )
    expect(
      screen.getByText('Every organization uses this prompt.'),
    ).toBeInTheDocument()
    expect(endpoints.getPrompt).toHaveBeenCalledWith(
      'imbi-api',
      'workflow-description',
      expect.anything(),
      null,
    )
  })

  it('creates the prompt with locked, prefilled fields', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.createPrompt).mockResolvedValue(
      {} as Awaited<ReturnType<typeof endpoints.createPrompt>>,
    )
    const { ServicePromptTab } = await import('../ServicePromptTab')
    render(<ServicePromptTab label="Assistant" service="imbi-assistant" />)

    fireEvent.click(
      await screen.findByRole('button', { name: 'Create assistant prompt' }),
    )
    const namespace = screen.getByLabelText(/namespace/i)
    expect(namespace).toHaveValue('imbi-assistant')
    expect(namespace).toBeDisabled()
    expect(screen.getByLabelText(/^slug/i)).toHaveValue('system')
    expect(screen.getByLabelText(/^slug/i)).toBeDisabled()
    expect(screen.getByLabelText(/^name(?!space)/i)).toHaveValue(
      'Assistant system prompt',
    )
    expect(screen.getByLabelText(/^type/i)).toHaveValue('core_system')

    fireEvent.click(screen.getByRole('button', { name: 'Create prompt' }))
    await waitFor(() =>
      expect(endpoints.createPrompt).toHaveBeenCalledWith(
        expect.objectContaining({
          name: 'Assistant system prompt',
          namespace: 'imbi-assistant',
          slug: 'system',
          type: 'core_system',
        }),
        null,
      ),
    )
  })

  it('targets the slackbot prompt', async () => {
    const endpoints = await import('@/api/endpoints')
    const { ServicePromptTab } = await import('../ServicePromptTab')
    render(<ServicePromptTab label="Slackbot" service="imbi-slackbot" />)

    expect(
      await screen.findByText('The slackbot prompt is not in the CMS yet'),
    ).toBeInTheDocument()
    expect(endpoints.getPrompt).toHaveBeenCalledWith(
      'imbi-slackbot',
      'system',
      expect.anything(),
      null,
    )
  })
})
