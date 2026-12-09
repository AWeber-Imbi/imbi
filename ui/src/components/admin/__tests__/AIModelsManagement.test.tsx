import { Route, Routes } from 'react-router-dom'

import { type QueryClient, useQueryClient } from '@tanstack/react-query'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { queryKeys } from '@/lib/queryKeys'
import { act, fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { AIModel, AIProvider, AIProviderDriver, Team } from '@/types'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createAIModel: vi.fn(),
  createAIProvider: vi.fn(),
  deleteAIModel: vi.fn(),
  deleteAIProvider: vi.fn(),
  deleteAIProviderCredentials: vi.fn(),
  discoverAIModels: vi.fn(),
  getDefaultAIModel: vi.fn(),
  importAIModels: vi.fn(),
  listAIModels: vi.fn(),
  listAIProviderDrivers: vi.fn(),
  listAIProviders: vi.fn(),
  listTeams: vi.fn(),
  setAIProviderCredentials: vi.fn(),
  setDefaultAIModel: vi.fn(),
  updateAIModel: vi.fn(),
  updateAIProvider: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    organizations: [],
    selectedOrganization: { slug: 'acme' },
  }),
}))

const canSetCredentials = vi.hoisted(() => ({ value: false }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: () => canSetCredentials.value,
}))

const platformAdmin = vi.hoisted(() => ({ value: false }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { is_admin: platformAdmin.value } }),
}))

const drivers: AIProviderDriver[] = [
  {
    ambient_auth: false,
    default_base_url: 'https://api.anthropic.com',
    description: 'Claude models from Anthropic.',
    icon: 'Sparkles',
    model_types: ['generative'],
    name: 'Anthropic',
    requires_base_url: false,
    slug: 'anthropic',
    supports_discovery: true,
    supports_iam: false,
  },
  {
    ambient_auth: false,
    default_base_url: 'https://api.openai.com/v1',
    description: 'GPT models from OpenAI.',
    icon: 'Bot',
    model_types: ['generative'],
    name: 'OpenAI',
    requires_base_url: false,
    slug: 'openai',
    supports_discovery: true,
    supports_iam: false,
  },
  {
    ambient_auth: false,
    default_base_url: 'https://api.typesafe.ai/v1',
    description: 'System One decision models, such as Jev.',
    icon: 'Scale',
    model_types: ['decision'],
    name: 'TypeSafe',
    requires_base_url: false,
    slug: 'typesafe',
    supports_discovery: false,
    supports_iam: false,
  },
]

const provider: AIProvider = {
  auth_kind: 'api_key',
  base_url: 'https://api.anthropic.com',
  credential_hint: 'abcd',
  credential_updated_at: '2026-08-01T00:00:00Z',
  description: 'Claude models from Anthropic.',
  driver: 'anthropic',
  enabled: true,
  enabled_model_count: 1,
  has_credentials: true,
  id: 'prov-1',
  is_builtin_driver: true,
  model_count: 1,
  name: 'Anthropic',
  project_id: null,
  region: null,
  slug: 'anthropic',
}

const model: AIModel = {
  access_scope: 'organization',
  allowed_teams: [],
  context_window: 200000,
  default_temperature: null,
  default_top_p: null,
  enabled: true,
  id: 'model-1',
  input_cost_per_million: 3,
  kind: 'chat',
  max_output_tokens: 8192,
  model_id: 'claude-fable-5-1',
  model_type: 'generative',
  month_to_date_spend: '12.5',
  monthly_spend_cap: 4000,
  name: 'Claude Fable 5.1',
  output_cost_per_million: 15,
  provider_id: 'prov-1',
  provider_name: 'Anthropic',
  slug: 'claude-fable-5-1',
  supports_forced_tool_choice: true,
  supports_structured_output: false,
}

const typesafe: AIProvider = {
  ...provider,
  base_url: null,
  description: null,
  driver: 'typesafe',
  enabled_model_count: 0,
  id: 'prov-ts',
  model_count: 0,
  name: 'TypeSafe',
  slug: 'typesafe',
}

const team = { id: 'team-1', name: 'Platform', slug: 'platform' } as Team

// The section reads :slug / :action from the admin route, so the dialogs
// only open when it is mounted under that route pattern.
const mountAt = async (path: string) => {
  window.history.pushState({}, '', path)
  const { AIModelsManagement } = await import('../AIModelsManagement')
  return render(
    <Routes>
      <Route
        element={<AIModelsManagement />}
        path="/admin/:section?/:slug?/:action?"
      />
    </Routes>,
  )
}

describe('AIModelsManagement', () => {
  beforeEach(async () => {
    vi.clearAllMocks()
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listAIProviderDrivers).mockResolvedValue(drivers)
    vi.mocked(endpoints.listAIProviders).mockResolvedValue([provider])
    vi.mocked(endpoints.listAIModels).mockResolvedValue([model])
    vi.mocked(endpoints.listTeams).mockResolvedValue([team])
    vi.mocked(endpoints.getDefaultAIModel).mockResolvedValue({ slug: null })
    vi.mocked(endpoints.setDefaultAIModel).mockResolvedValue({
      slug: 'claude-fable-5-1',
    })
    vi.mocked(endpoints.createAIModel).mockResolvedValue(model)
    vi.mocked(endpoints.updateAIModel).mockResolvedValue(model)
    vi.mocked(endpoints.updateAIProvider).mockResolvedValue(provider)
    vi.mocked(endpoints.deleteAIProvider).mockResolvedValue(undefined)
    vi.mocked(endpoints.setAIProviderCredentials).mockResolvedValue(provider)
    vi.mocked(endpoints.deleteAIProviderCredentials).mockResolvedValue({
      ...provider,
      auth_kind: 'none',
      credential_hint: null,
      credential_updated_at: null,
      has_credentials: false,
    })
    vi.mocked(endpoints.discoverAIModels).mockResolvedValue({
      fetched_at: '2026-09-04T00:00:00Z',
      models: [
        {
          already_configured: true,
          context_window: 200000,
          created_at: null,
          display_name: 'Claude Fable 5.1',
          max_output_tokens: 8192,
          model_id: 'claude-fable-5-1',
        },
        {
          already_configured: false,
          context_window: 200000,
          created_at: null,
          display_name: 'Claude Opus 5',
          max_output_tokens: 8192,
          model_id: 'claude-opus-5',
        },
      ],
    })
    vi.mocked(endpoints.importAIModels).mockResolvedValue({
      created: [],
      skipped: [],
    })
  })

  it('sets the organization default model', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models')

    const select = await screen.findByRole('combobox', {
      name: 'Default model',
    })
    await waitFor(() =>
      expect(endpoints.getDefaultAIModel).toHaveBeenCalledWith(
        'acme',
        undefined,
        expect.anything(),
      ),
    )
    fireEvent.click(select)
    fireEvent.click(
      await screen.findByRole('option', { name: /claude-fable-5-1/ }),
    )

    await waitFor(() =>
      expect(endpoints.setDefaultAIModel).toHaveBeenCalledWith(
        'acme',
        'claude-fable-5-1',
        undefined,
      ),
    )
    await waitFor(() => expect(select).toHaveTextContent('claude-fable-5-1'))
  })

  it('shows a read error of the default model, not "No model"', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.getDefaultAIModel)
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValueOnce({ slug: 'claude-fable-5-1' })
    await mountAt('/admin/ai-models')

    const retry = await screen.findByRole('button', { name: 'Retry' })
    expect(screen.getByText(/Could not load the default model/)).toBeTruthy()
    expect(screen.queryByRole('combobox', { name: 'Default model' })).toBeNull()
    fireEvent.click(retry)
    // The pending retry shows a disabled select; wait for the response.
    await waitFor(() => {
      const select = screen.getByRole('combobox', { name: 'Default model' })
      expect(select).toBeEnabled()
      expect(select).toHaveTextContent('claude-fable-5-1')
    })
  })

  it('renders configured providers and unconfigured drivers as ghost rows', async () => {
    await mountAt('/admin/ai-models')

    await waitFor(() =>
      expect(screen.getByText('Anthropic')).toBeInTheDocument(),
    )
    // OpenAI and TypeSafe have no configured provider, so each renders
    // as a ghost row.
    expect(screen.getByText('OpenAI')).toBeInTheDocument()
    expect(screen.getByText('TypeSafe')).toBeInTheDocument()
    expect(screen.getAllByText('Set up')).toHaveLength(2)
    expect(screen.getByText('Key set')).toBeInTheDocument()
    expect(screen.getByText('••••abcd')).toBeInTheDocument()
    // Anthropic has credentials and a discovery-capable driver.
    expect(
      screen.getByRole('button', { name: /discover models from anthropic/i }),
    ).toBeInTheDocument()
  })

  it.each([
    ['Type', /Not set up/, 'OpenAI', 'Anthropic'],
    ['Credentials', /Key set/, 'Anthropic', 'OpenAI'],
  ])('filters by the %s header facet', async (label, option, kept, gone) => {
    await mountAt('/admin/ai-models')
    await screen.findByText(gone)
    fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
    fireEvent.click(await screen.findByRole('checkbox', { name: option }))
    expect(screen.getByText(kept)).toBeInTheDocument()
    expect(screen.queryByText(gone)).not.toBeInTheDocument()
  })

  it('hides a provider column from the column picker', async () => {
    await mountAt('/admin/ai-models')
    await screen.findByText('Anthropic')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Base URL' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-ai-providers',
      '["url"]',
    )
  })

  it('lists a provider’s models when the row is expanded', async () => {
    await mountAt('/admin/ai-models')

    await waitFor(() =>
      expect(screen.getByText('Anthropic')).toBeInTheDocument(),
    )
    expect(screen.queryByText('claude-fable-5-1')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /expand anthropic/i }))

    await waitFor(() =>
      expect(screen.getByText('Claude Fable 5.1')).toBeInTheDocument(),
    )
    expect(screen.getByText('claude-fable-5-1')).toBeInTheDocument()
    expect(screen.getByText('All teams')).toBeInTheDocument()
    expect(screen.getByText('$12.50 / $4,000/mo')).toBeInTheDocument()
    expect(screen.getByText('Generative')).toBeInTheDocument()
  })

  it('patches enabled when a model switch is toggled', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models')

    await waitFor(() =>
      expect(screen.getByText('Anthropic')).toBeInTheDocument(),
    )
    fireEvent.click(screen.getByRole('button', { name: /expand anthropic/i }))
    await waitFor(() =>
      expect(
        screen.getByRole('switch', { name: /disable claude fable 5\.1/i }),
      ).toBeInTheDocument(),
    )

    fireEvent.click(
      screen.getByRole('switch', { name: /disable claude fable 5\.1/i }),
    )

    await waitFor(() =>
      expect(endpoints.updateAIModel).toHaveBeenCalledWith('acme', 'model-1', [
        { op: 'replace', path: '/enabled', value: false },
      ]),
    )
  })

  it('creates a model with access scope and teams from the two-step dialog', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/new-model?provider=prov-1')

    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument())
    fireEvent.change(screen.getByLabelText(/model name or url/i), {
      target: { value: 'claude-opus-5' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))

    await waitFor(() =>
      expect(screen.getByText('Allowed teams')).toBeInTheDocument(),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Platform' }))
    fireEvent.click(screen.getByRole('button', { name: 'Create model' }))

    await waitFor(() =>
      expect(endpoints.createAIModel).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({
          access_scope: 'restricted',
          allowed_team_ids: ['team-1'],
          model_id: 'claude-opus-5',
          provider_id: 'prov-1',
        }),
      ),
    )
  })

  it('creates a decision model on a TypeSafe provider', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listAIProviders).mockResolvedValue([provider, typesafe])
    await mountAt('/admin/ai-models/new-model?provider=prov-ts')

    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument())
    await waitFor(() =>
      expect(screen.getByRole('radio', { name: 'Decision' })).toHaveAttribute(
        'aria-checked',
        'true',
      ),
    )
    expect(screen.getByRole('radio', { name: 'Generative' })).toBeDisabled()
    expect(
      screen.getByText('This provider serves only decision models.'),
    ).toBeInTheDocument()
    expect(screen.queryByText('Interface')).not.toBeInTheDocument()

    fireEvent.change(screen.getByLabelText(/model name or url/i), {
      target: { value: 'jev-latest' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() =>
      expect(screen.getByText('Allowed teams')).toBeInTheDocument(),
    )
    expect(
      screen.queryByLabelText('Default temperature'),
    ).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Create model' }))

    await waitFor(() =>
      expect(endpoints.createAIModel).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({
          default_temperature: null,
          default_top_p: null,
          model_id: 'jev-latest',
          model_type: 'decision',
          provider_id: 'prov-ts',
        }),
      ),
    )
  })

  it('switches the model type when the provider changes driver', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listAIProviders).mockResolvedValue([provider, typesafe])
    await mountAt('/admin/ai-models/new-model?provider=prov-1')

    await waitFor(() =>
      expect(screen.getByRole('radio', { name: 'Generative' })).toHaveAttribute(
        'aria-checked',
        'true',
      ),
    )
    expect(screen.getByRole('radio', { name: 'Decision' })).toBeDisabled()
    expect(screen.getByText('Interface')).toBeInTheDocument()
  })

  it('patches only the changed fields when a model is edited', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/model-1/edit')

    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument())
    fireEvent.change(screen.getByLabelText(/display name/i), {
      target: { value: 'Fable 5.1' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))

    await waitFor(() =>
      expect(screen.getByLabelText(/context window/i)).toBeInTheDocument(),
    )
    fireEvent.change(screen.getByLabelText(/context window/i), {
      target: { value: '150000' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))

    await waitFor(() =>
      expect(endpoints.updateAIModel).toHaveBeenCalledWith(
        'acme',
        'model-1',
        expect.arrayContaining([
          { op: 'replace', path: '/name', value: 'Fable 5.1' },
          { op: 'replace', path: '/context_window', value: 150000 },
        ]),
      ),
    )
    // Untouched fields must stay out of the patch.
    const ops = vi.mocked(endpoints.updateAIModel).mock.calls[0][2]
    expect(ops.map((op) => op.path).sort()).toEqual([
      '/context_window',
      '/name',
    ])
  })

  it('patches the cache prices of a model', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/model-1/edit')

    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() =>
      expect(screen.getByLabelText(/cache read cost/i)).toBeInTheDocument(),
    )
    fireEvent.change(screen.getByLabelText(/cache read cost/i), {
      target: { value: '0.3' },
    })
    fireEvent.change(screen.getByLabelText(/cache write \(5m\) cost/i), {
      target: { value: '3.75' },
    })
    fireEvent.change(screen.getByLabelText(/cache write \(1h\) cost/i), {
      target: { value: '6' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))

    await waitFor(() =>
      expect(endpoints.updateAIModel).toHaveBeenCalledWith('acme', 'model-1', [
        { op: 'replace', path: '/cache_read_cost_per_million', value: 0.3 },
        { op: 'replace', path: '/cache_write_1h_cost_per_million', value: 6 },
        { op: 'replace', path: '/cache_write_cost_per_million', value: 3.75 },
      ]),
    )
  })

  it('patches the structured output flag of a model', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/model-1/edit')

    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() =>
      expect(screen.getByLabelText('Structured output')).toBeInTheDocument(),
    )
    fireEvent.click(screen.getByLabelText('Structured output'))
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))

    await waitFor(() =>
      expect(endpoints.updateAIModel).toHaveBeenCalledWith('acme', 'model-1', [
        { op: 'replace', path: '/supports_structured_output', value: true },
      ]),
    )
  })

  it('patches the forced tool choice flag of a model', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/model-1/edit')

    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() =>
      expect(screen.getByLabelText('Structured output')).toBeInTheDocument(),
    )
    expect(screen.queryByLabelText('Forced tool choice')).toBeNull()
    fireEvent.click(screen.getByLabelText('Structured output'))
    fireEvent.click(screen.getByLabelText('Forced tool choice'))
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))

    await waitFor(() =>
      expect(endpoints.updateAIModel).toHaveBeenCalledWith('acme', 'model-1', [
        { op: 'replace', path: '/supports_forced_tool_choice', value: false },
        { op: 'replace', path: '/supports_structured_output', value: true },
      ]),
    )
  })

  it('rejects a non-numeric entry instead of clearing it', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/model-1/edit')

    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() =>
      expect(screen.getByLabelText(/context window/i)).toBeInTheDocument(),
    )

    fireEvent.change(screen.getByLabelText(/context window/i), {
      target: { value: '20k' },
    })

    await waitFor(() =>
      expect(screen.getByText('Enter a number.')).toBeInTheDocument(),
    )
    expect(screen.getByLabelText(/context window/i)).toHaveValue('20k')
    expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled()
    expect(endpoints.updateAIModel).not.toHaveBeenCalled()
  })

  it('deletes a model only after the confirmation is accepted', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/model-1/edit')

    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: 'Delete model' }),
      ).toBeInTheDocument(),
    )

    fireEvent.click(screen.getByRole('button', { name: 'Delete model' }))
    // The footer button only opens the confirmation.
    expect(endpoints.deleteAIModel).not.toHaveBeenCalled()

    await waitFor(() =>
      expect(screen.getByText('Delete Claude Fable 5.1?')).toBeInTheDocument(),
    )
    // Two buttons share the label; the confirming one is in the alert.
    const confirm = within(screen.getByRole('alertdialog'))
    fireEvent.click(confirm.getByRole('button', { name: 'Delete model' }))

    await waitFor(() =>
      expect(endpoints.deleteAIModel).toHaveBeenCalledWith('acme', 'model-1'),
    )
  })

  it('patches a provider from the edit-provider route', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/prov-1/edit-provider')

    await waitFor(() =>
      expect(screen.getByText('Edit Anthropic')).toBeInTheDocument(),
    )
    // The driver is fixed once models point at the provider.
    expect(screen.getByRole('combobox', { name: 'Driver' })).toBeDisabled()

    fireEvent.change(screen.getByLabelText(/^name/i), {
      target: { value: 'Anthropic Production' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))

    await waitFor(() =>
      expect(endpoints.updateAIProvider).toHaveBeenCalledWith(
        'acme',
        'prov-1',
        [{ op: 'replace', path: '/name', value: 'Anthropic Production' }],
      ),
    )
  })

  it('sets the http:// flag of a gateway only with the permission', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listAIProviders).mockResolvedValue([
      {
        ...provider,
        base_url: 'http://litellm.imbi:4000',
        driver: 'openai_compatible',
      },
    ])
    canSetCredentials.value = false
    const view = await mountAt('/admin/ai-models/prov-1/edit-provider')
    const flag = await screen.findByRole('switch', {
      name: 'Allow http:// for agents',
    })
    expect(flag).toBeDisabled()
    // The base URL also controls where the key goes.
    expect(screen.getByLabelText(/^base url/i)).toBeDisabled()
    expect(
      screen.getAllByText(/needs the ai_model:credentials permission/),
    ).toHaveLength(2)
    view.unmount()

    canSetCredentials.value = true
    await mountAt('/admin/ai-models/prov-1/edit-provider')
    fireEvent.click(
      await screen.findByRole('switch', { name: 'Allow http:// for agents' }),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() =>
      expect(endpoints.updateAIProvider).toHaveBeenCalledWith(
        'acme',
        'prov-1',
        [{ op: 'replace', path: '/allow_insecure_http', value: true }],
      ),
    )
    canSetCredentials.value = false
  })

  it('sets the platform AWS credentials only as a platform admin', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listAIProviderDrivers).mockResolvedValue([
      ...drivers,
      {
        ambient_auth: true,
        default_base_url: null,
        description: 'Models on AWS Bedrock.',
        icon: 'Cloud',
        model_types: ['generative'],
        name: 'AWS Bedrock',
        requires_base_url: false,
        slug: 'bedrock',
        supports_discovery: true,
        supports_iam: true,
      },
    ])
    vi.mocked(endpoints.listAIProviders).mockResolvedValue([
      {
        ...provider,
        base_url: null,
        driver: 'bedrock',
        region: 'us-east-1',
      },
    ])
    // An organization admin sees the flag, but cannot change it.
    canSetCredentials.value = true
    platformAdmin.value = false
    const view = await mountAt('/admin/ai-models/prov-1/edit-provider')
    const flag = await screen.findByRole('switch', {
      name: 'Use the platform AWS credentials',
    })
    expect(flag).toBeDisabled()
    expect(
      screen.getByText(/Only a platform administrator can change it/),
    ).toBeInTheDocument()
    view.unmount()

    platformAdmin.value = true
    await mountAt('/admin/ai-models/prov-1/edit-provider')
    fireEvent.click(
      await screen.findByRole('switch', {
        name: 'Use the platform AWS credentials',
      }),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() =>
      expect(endpoints.updateAIProvider).toHaveBeenCalledWith(
        'acme',
        'prov-1',
        [{ op: 'replace', path: '/use_platform_credentials', value: true }],
      ),
    )
    canSetCredentials.value = false
    platformAdmin.value = false
  })

  it('does not send an http:// flag that a list refresh changed', async () => {
    const endpoints = await import('@/api/endpoints')
    const gateway: AIProvider = {
      ...provider,
      allow_insecure_http: true,
      base_url: 'http://litellm.imbi:4000',
      driver: 'openai_compatible',
    }
    vi.mocked(endpoints.listAIProviders).mockResolvedValue([gateway])
    canSetCredentials.value = true
    let client: QueryClient | undefined
    const GrabClient = () => {
      client = useQueryClient()
      return null
    }
    window.history.pushState({}, '', '/admin/ai-models/prov-1/edit-provider')
    const { AIModelsManagement } = await import('../AIModelsManagement')
    render(
      <>
        <GrabClient />
        <Routes>
          <Route
            element={<AIModelsManagement />}
            path="/admin/:section?/:slug?/:action?"
          />
        </Routes>
      </>,
    )
    await screen.findByText('Edit Anthropic')
    // Another user clears the flag while this dialog is open, and a list
    // refresh reads it.
    vi.mocked(endpoints.listAIProviders).mockResolvedValue([
      { ...gateway, allow_insecure_http: false },
    ])
    await act(async () => {
      await client?.refetchQueries({ queryKey: queryKeys.aiProviders('acme') })
      // Let the query notify the section before the save.
      await new Promise((resolve) => setTimeout(resolve, 0))
    })
    fireEvent.change(screen.getByLabelText(/^name/i), {
      target: { value: 'Gateway' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() =>
      expect(endpoints.updateAIProvider).toHaveBeenCalledWith(
        'acme',
        'prov-1',
        [{ op: 'replace', path: '/name', value: 'Gateway' }],
      ),
    )
    canSetCredentials.value = false
  })

  it('does not offer the http:// flag for other drivers', async () => {
    await mountAt('/admin/ai-models/prov-1/edit-provider')
    await screen.findByText('Edit Anthropic')
    expect(
      screen.queryByRole('switch', { name: 'Allow http:// for agents' }),
    ).not.toBeInTheDocument()
  })

  it('shows the driver default base URL as a hint, not a value', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listAIProviders).mockResolvedValue([
      { ...provider, base_url: null },
    ])
    await mountAt('/admin/ai-models/prov-1/edit-provider')

    await waitFor(() =>
      expect(screen.getByText('Edit Anthropic')).toBeInTheDocument(),
    )
    const input = screen.getByLabelText(/^base url/i)
    expect(input).toHaveValue('')
    expect(input).toHaveAttribute('placeholder', 'https://api.anthropic.com')
    expect(
      screen.getByText('https://api.anthropic.com (default)'),
    ).toBeInTheDocument()
  })

  it('blocks provider deletion while it still serves models', async () => {
    await mountAt('/admin/ai-models/prov-1/edit-provider')

    await waitFor(() =>
      expect(screen.getByText('Edit Anthropic')).toBeInTheDocument(),
    )
    // model_count is 1 in the fixture.
    expect(
      screen.getByRole('button', { name: 'Delete provider' }),
    ).toBeDisabled()
  })

  it('sets provider credentials from the credentials route', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/prov-1/credentials')

    await waitFor(() =>
      expect(screen.getByText('Anthropic credentials')).toBeInTheDocument(),
    )
    fireEvent.change(screen.getByLabelText(/api key/i), {
      target: { value: 'sk-new-key' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save key' }))

    await waitFor(() =>
      expect(endpoints.setAIProviderCredentials).toHaveBeenCalledWith(
        'acme',
        'prov-1',
        'sk-new-key',
      ),
    )
  })

  it('lists discovered models and imports the ones selected', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/prov-1/discover')

    await waitFor(() =>
      expect(screen.getByText('Claude Opus 5')).toBeInTheDocument(),
    )
    expect(endpoints.discoverAIModels).toHaveBeenCalledWith('acme', 'prov-1')
    // The already-configured model is listed but cannot be selected.
    expect(screen.getByText('Already configured')).toBeInTheDocument()
    expect(
      screen.getByRole('checkbox', { name: 'Claude Fable 5.1' }),
    ).toBeDisabled()

    fireEvent.click(screen.getByRole('checkbox', { name: 'Claude Opus 5' }))
    fireEvent.click(screen.getByRole('button', { name: 'Import 1 model' }))

    await waitFor(() =>
      expect(endpoints.importAIModels).toHaveBeenCalledWith('acme', 'prov-1', {
        models: [
          expect.objectContaining({
            display_name: 'Claude Opus 5',
            model_id: 'claude-opus-5',
          }),
        ],
      }),
    )
  })

  it('removes provider credentials from the credentials dialog', async () => {
    const endpoints = await import('@/api/endpoints')
    await mountAt('/admin/ai-models/prov-1/credentials')

    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: 'Remove key' }),
      ).toBeInTheDocument(),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Remove key' }))
    expect(endpoints.deleteAIProviderCredentials).not.toHaveBeenCalled()

    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Remove' })).toBeVisible(),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))

    await waitFor(() =>
      expect(endpoints.deleteAIProviderCredentials).toHaveBeenCalledWith(
        'acme',
        'prov-1',
      ),
    )
  })
})
