import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import {
  fetchConfigurationValues,
  listConfigurationKeys,
  listProjectPlugins,
  setConfigurationValue,
} from '@/api/endpoints'
import { ConfigurationTab } from '@/components/project/ConfigurationTab'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { act, render, screen, waitFor } from '@/test/utils'
import type { ConfigKeyValueResponse, Environment } from '@/types'

vi.mock('@/api/endpoints', () => ({
  deleteConfigurationKey: vi.fn(),
  fetchConfigurationHistory: vi.fn(async () => []),
  fetchConfigurationValues: vi.fn(),
  getConfigurationPrefix: vi.fn(async () => ({ prefix: 'imbi/acme/' })),
  listConfigurationKeys: vi.fn(),
  listProjectPlugins: vi.fn(async () => [
    { label: 'AWS SSM', plugin_id: 'aws', plugin_type: 'configuration' },
  ]),
  setConfigurationValue: vi.fn(() => new Promise(() => {})),
}))

const PASSWORD_KEY = 'imbi/acme/db/password'
const USER_KEY = 'imbi/acme/db/user'

const environments = [
  { name: 'Staging', slug: 'staging', sort_order: 1 },
  { name: 'Production', slug: 'production', sort_order: 2 },
] as unknown as Environment[]

const keyList = (secret = false) => [
  {
    data_type: secret ? 'secret' : 'string',
    key: PASSWORD_KEY,
    last_modified: null,
    secret,
  },
  { data_type: 'string', key: USER_KEY, last_modified: null, secret: false },
]

const value = (key: string, val: string): ConfigKeyValueResponse => ({
  data_type: 'string',
  key,
  last_modified: null,
  secret: false,
  value: val,
})

// Resolves the values query per environment from `byEnv`; a missing entry
// leaves the query pending forever.
function stubValues(
  byEnv: Record<string, (() => Promise<ConfigKeyValueResponse[]>) | undefined>,
) {
  vi.mocked(fetchConfigurationValues).mockImplementation(
    (_org, _project, _keys, params) => {
      const handler = byEnv[params?.environment ?? '']
      if (!handler) return new Promise(() => {})
      return handler()
    },
  )
}

const renderTab = () =>
  render(
    <ThemeProvider>
      <ConfigurationTab
        environments={environments}
        orgSlug="acme"
        projectId="proj-1"
      />
    </ThemeProvider>,
  )

const duplicateButton = async () =>
  await screen.findByRole('button', { name: /duplicate/i })

describe('ConfigurationTab Duplicate action', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(setConfigurationValue).mockImplementation(
      () => new Promise(() => {}) as never,
    )
    vi.mocked(listConfigurationKeys).mockImplementation(
      async () => keyList() as never,
    )
  })

  it('disables Duplicate while an environment value query is pending', async () => {
    stubValues({
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
    renderTab()
    const button = await duplicateButton()
    await waitFor(() => expect(button).toBeDisabled())
    expect(button).toHaveAccessibleDescription('Values are still loading')
  })

  it('disables Duplicate when a value query rejects with 403', async () => {
    stubValues({
      production: () => Promise.reject(new ApiError(403, 'Forbidden')),
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
    renderTab()
    const button = await duplicateButton()
    await waitFor(() =>
      expect(button).toHaveAccessibleDescription(
        'Values failed to load for Production',
      ),
    )
    expect(button).toBeDisabled()
  })

  it('disables Duplicate when the values response omits the key for an environment', async () => {
    stubValues({
      production: async () => [value(USER_KEY, 'user-prod')],
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
    renderTab()
    const button = await duplicateButton()
    await waitFor(() =>
      expect(button).toHaveAccessibleDescription(
        'Values are unavailable for Production',
      ),
    )
    expect(button).toBeDisabled()
  })

  it('enables Duplicate once every environment value has landed, and writes each environment value on Save', async () => {
    stubValues({
      production: async () => [value(PASSWORD_KEY, 'pw-prod')],
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
    renderTab()
    const button = await duplicateButton()
    await waitFor(() => expect(button).toBeEnabled())

    const user = userEvent.setup()
    await user.click(button)
    await user.click(await screen.findByRole('button', { name: /save/i }))

    await waitFor(() => expect(setConfigurationValue).toHaveBeenCalledTimes(2))
    expect(setConfigurationValue).toHaveBeenCalledWith(
      'acme',
      'proj-1',
      'imbi/acme/db/',
      { data_type: 'string', secret: false, value: 'pw-staging' },
      { environment: 'staging', source: 'aws' },
    )
    expect(setConfigurationValue).toHaveBeenLastCalledWith(
      'acme',
      'proj-1',
      'imbi/acme/db/',
      { data_type: 'string', secret: false, value: 'pw-prod' },
      { environment: 'production', source: 'aws' },
    )
  })

  it('preserves an explicitly empty source value when duplicating', async () => {
    stubValues({
      production: async () => [value(PASSWORD_KEY, '')],
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
    renderTab()
    const button = await duplicateButton()
    await waitFor(() => expect(button).toBeEnabled())

    const user = userEvent.setup()
    await user.click(button)
    await user.click(await screen.findByRole('button', { name: /save/i }))

    await waitFor(() => expect(setConfigurationValue).toHaveBeenCalledTimes(2))
    expect(setConfigurationValue).toHaveBeenCalledWith(
      'acme',
      'proj-1',
      'imbi/acme/db/',
      { data_type: 'string', secret: false, value: 'pw-staging' },
      { environment: 'staging', source: 'aws' },
    )
    expect(setConfigurationValue).toHaveBeenCalledWith(
      'acme',
      'proj-1',
      'imbi/acme/db/',
      { data_type: 'string', secret: false, value: '' },
      { environment: 'production', source: 'aws' },
    )
  })

  it('duplicates a key whose source values are all empty', async () => {
    stubValues({
      production: async () => [value(PASSWORD_KEY, '')],
      staging: async () => [value(PASSWORD_KEY, '')],
    })
    renderTab()
    const button = await duplicateButton()
    await waitFor(() => expect(button).toBeEnabled())

    const user = userEvent.setup()
    await user.click(button)
    await user.click(await screen.findByRole('button', { name: /save/i }))

    await waitFor(() => expect(setConfigurationValue).toHaveBeenCalledTimes(2))
    for (const env of ['staging', 'production']) {
      expect(setConfigurationValue).toHaveBeenCalledWith(
        'acme',
        'proj-1',
        'imbi/acme/db/',
        { data_type: 'string', secret: false, value: '' },
        { environment: env, source: 'aws' },
      )
    }
  })

  it('uses the pending type override when duplicating', async () => {
    stubValues({
      production: async () => [value(PASSWORD_KEY, 'pw-prod')],
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
    renderTab()
    const button = await duplicateButton()
    await waitFor(() => expect(button).toBeEnabled())

    const user = userEvent.setup()
    await user.click(screen.getByRole('radio', { name: 'Secret' }))
    await user.click(button)
    await user.click(await screen.findByRole('button', { name: /save/i }))

    await waitFor(() =>
      expect(setConfigurationValue).toHaveBeenLastCalledWith(
        'acme',
        'proj-1',
        'imbi/acme/db/',
        { data_type: 'secret', secret: true, value: 'pw-prod' },
        { environment: 'production', source: 'aws' },
      ),
    )
  })
})

describe('ConfigurationTab value save', () => {
  it('keeps the typed value during the write, then marks it saved', async () => {
    vi.mocked(listConfigurationKeys).mockImplementation(
      async () => keyList() as never,
    )
    stubValues({
      production: async () => [value(PASSWORD_KEY, 'old-prod')],
      staging: async () => [value(PASSWORD_KEY, 'old-staging')],
    })
    let finish = () => {}
    vi.mocked(setConfigurationValue).mockImplementation(
      () => new Promise<void>((resolve) => (finish = resolve)) as never,
    )
    renderTab()
    const user = userEvent.setup()
    const input = await screen.findByDisplayValue('old-staging')
    await user.clear(input)
    // Not `type`: its click loses focus to the panels in jsdom.
    await user.keyboard('new-staging')
    await user.tab()
    expect(input).toHaveValue('new-staging')
    expect(screen.queryByText('Staging saved')).not.toBeInTheDocument()

    stubValues({
      production: async () => [value(PASSWORD_KEY, 'old-prod')],
      staging: async () => [value(PASSWORD_KEY, 'new-staging')],
    })
    finish()
    expect(await screen.findByText('Staging saved')).toBeInTheDocument()
    expect(input).toHaveValue('new-staging')
  })
})

describe('ConfigurationTab unacknowledged writes', () => {
  it('keeps the create form open when the key list does not refresh', async () => {
    vi.mocked(setConfigurationValue).mockResolvedValue(undefined as never)
    stubValues({
      production: async () => [value(PASSWORD_KEY, 'pw-prod')],
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
    renderTab()
    const user = userEvent.setup()
    const button = await duplicateButton()
    await waitFor(() => expect(button).toBeEnabled())
    await user.click(button)
    vi.mocked(listConfigurationKeys).mockRejectedValue(new ApiError(403, 'no'))
    const save = screen.getByRole('button', { name: /save/i })
    save.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(setConfigurationValue).toHaveBeenCalled())
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)))
    expect(save).toBeInTheDocument()
  })

  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(listConfigurationKeys).mockImplementation(
      async () => keyList() as never,
    )
    stubValues({
      production: async () => [value(PASSWORD_KEY, 'old-prod')],
      staging: async () => [value(PASSWORD_KEY, 'old-staging')],
    })
  })

  const edit = async (input: HTMLElement, text: string) => {
    const user = userEvent.setup()
    await user.clear(input)
    await user.keyboard(text)
    await user.tab()
  }

  it('keeps the value when the refetch after a save fails', async () => {
    vi.mocked(setConfigurationValue).mockResolvedValue(undefined as never)
    renderTab()
    const input = await screen.findByDisplayValue('old-staging')
    stubValues({ staging: () => Promise.reject(new ApiError(403, 'no')) })
    await edit(input, 'new-staging')
    expect(await screen.findByText('Staging saved')).toBeInTheDocument()
    expect(input).toHaveValue('new-staging')
  })

  it('restores the last saved value when a newer save fails', async () => {
    vi.mocked(setConfigurationValue)
      .mockResolvedValueOnce(undefined as never)
      .mockRejectedValueOnce(new ApiError(500, 'no'))
    renderTab()
    const input = await screen.findByDisplayValue('old-staging')
    stubValues({ staging: () => Promise.reject(new ApiError(403, 'no')) })
    await edit(input, 'first')
    expect(await screen.findByText('Staging saved')).toBeInTheDocument()
    await edit(input, 'second')
    await waitFor(() => expect(input).toHaveValue('first'))
    expect(screen.queryByText('Staging saved')).not.toBeInTheDocument()
  })

  it('keeps a newer pending value when an older save fails', async () => {
    const fail: (() => void)[] = []
    vi.mocked(setConfigurationValue).mockImplementation(
      () =>
        new Promise<void>((_, reject) =>
          fail.push(() => reject(new ApiError(500, 'no'))),
        ) as never,
    )
    renderTab()
    const input = await screen.findByDisplayValue('old-staging')
    await edit(input, 'a')
    await edit(input, 'b')
    await edit(input, 'a')
    await waitFor(() => expect(fail).toHaveLength(3))
    await act(async () => fail[0]())
    expect(input).toHaveValue('a')
  })
})

describe('ConfigurationTab session replay', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    stubValues({
      production: async () => [value(PASSWORD_KEY, 'pw-prod')],
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
  })

  it('blocks secret values from session replay', async () => {
    vi.mocked(listConfigurationKeys).mockImplementation(
      async () => keyList(true) as never,
    )
    renderTab()
    const reveal = await screen.findAllByRole('button', {
      name: 'Reveal value',
    })
    expect(reveal).toHaveLength(2)
    for (const button of reveal) {
      expect(button.closest('[data-ph-no-capture]')).not.toBeNull()
    }
  })

  it('records non-secret values', async () => {
    vi.mocked(listConfigurationKeys).mockImplementation(
      async () => keyList() as never,
    )
    renderTab()
    const input = await screen.findByDisplayValue('pw-staging')
    expect(input.closest('[data-ph-no-capture]')).toBeNull()
    expect(document.querySelector('[data-ph-no-capture]')).toBeNull()
  })
})

describe('ConfigurationTab history', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(listConfigurationKeys).mockImplementation(
      async () => keyList() as never,
    )
    stubValues({
      production: async () => [value(PASSWORD_KEY, 'pw-prod')],
      staging: async () => [value(PASSWORD_KEY, 'pw-staging')],
    })
  })

  it('hides the history button when the source has no history', async () => {
    renderTab()
    await duplicateButton()
    expect(
      screen.queryByRole('button', { name: /show history/i }),
    ).not.toBeInTheDocument()
  })

  it('opens the history dialog for one environment', async () => {
    vi.mocked(listProjectPlugins).mockResolvedValueOnce([
      {
        label: 'AWS SSM',
        plugin_id: 'aws',
        plugin_type: 'configuration',
        supports_history: true,
      },
    ] as never)
    renderTab()
    await userEvent.click(
      await screen.findByRole('button', {
        name: 'Show history for Production',
      }),
    )
    expect(await screen.findByText('No history.')).toBeInTheDocument()
  })
})

describe('ConfigurationTab deep link', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(listConfigurationKeys).mockImplementation(
      async () => keyList() as never,
    )
    stubValues({
      production: async () => [
        value(PASSWORD_KEY, 'pw-prod'),
        value(USER_KEY, 'user-prod'),
      ],
      staging: async () => [
        value(PASSWORD_KEY, 'pw-staging'),
        value(USER_KEY, 'user-staging'),
      ],
    })
  })

  afterEach(() => window.history.replaceState(null, '', '/'))

  it('selects the key named in ?key=', async () => {
    window.history.replaceState(null, '', `/?key=${USER_KEY}`)
    renderTab()
    expect(await screen.findByDisplayValue('user-staging')).toBeInTheDocument()
  })

  it('holds the detail pane until every key list resolves', async () => {
    vi.mocked(listConfigurationKeys).mockImplementation(
      (_org, _project, params) =>
        (params?.environment === 'production'
          ? new Promise(() => {})
          : Promise.resolve(keyList())) as never,
    )
    renderTab()
    await waitFor(() => expect(listConfigurationKeys).toHaveBeenCalledTimes(2))
    expect(screen.queryByDisplayValue('pw-staging')).not.toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: /duplicate/i }),
    ).not.toBeInTheDocument()
  })

  it('writes the selected key to ?key=', async () => {
    renderTab()
    await screen.findByDisplayValue('pw-staging')
    await userEvent.click(screen.getByRole('button', { name: USER_KEY }))
    expect(new URLSearchParams(window.location.search).get('key')).toBe(
      USER_KEY,
    )
  })
})
