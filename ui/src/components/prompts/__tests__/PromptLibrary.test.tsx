import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { act, fireEvent, render, screen, waitFor } from '@/test/utils'

import { prompt, version } from './fixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { id: 'org-1', name: 'Acme', slug: 'acme' },
  }),
}))

vi.mock('@/api/endpoints', () => ({
  createPrompt: vi.fn(),
  createPromptVersion: vi.fn(),
  deletePrompt: vi.fn(),
  deletePromptLabel: vi.fn(),
  getPrompt: vi.fn(),
  listAIModels: vi.fn(),
  listPrompts: vi.fn(),
  listPromptVersions: vi.fn(),
  setPromptDefaultLabel: vi.fn(),
  setPromptLabel: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

interface TestUser {
  is_admin: boolean
  organizations?: { organization_slug: string; permissions: string[] }[]
  permissions: string[]
}

const auth = vi.hoisted(() => ({
  user: { is_admin: true, permissions: [] } as TestUser,
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }))

const assistant = prompt({
  id: 'prm-2',
  latest_version: 5,
  namespace: 'imbi-assistant',
  ref: 'imbi-assistant/system',
  slug: 'system',
})

async function renderLibrary(
  path = '/admin/prompts',
  namespace?: string,
  org: null | string = null,
) {
  window.history.pushState({}, '', path)
  const { PromptLibrary } = await import('../PromptLibrary')
  const { PromptOrgContext } = await import('../promptOrg')
  return render(
    <PromptOrgContext.Provider value={org}>
      <PromptLibrary namespace={namespace} />
    </PromptOrgContext.Provider>,
  )
}

describe('PromptLibrary', () => {
  // Load the component once, outside the 5 s test timeout. On CI the
  // cold import of the CodeMirror prompt editor takes longer than that.
  beforeAll(async () => {
    await import('../PromptLibrary')
  }, 60_000)

  beforeEach(async () => {
    auth.user = { is_admin: true, permissions: [] }
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listAIModels).mockResolvedValue([])
    vi.mocked(endpoints.listPrompts).mockResolvedValue([prompt(), assistant])
    vi.mocked(endpoints.getPrompt).mockResolvedValue(prompt())
    vi.mocked(endpoints.listPromptVersions).mockResolvedValue([
      version(2),
      version(1),
    ])
  })

  it('lists the prompts in a table', async () => {
    await renderLibrary()
    const row = (await screen.findByText('imbi-assistant/system')).closest(
      'tr',
    )!
    expect(row).toHaveTextContent('imbi-assistant')
    expect(row).toHaveTextContent('v5')
    expect(screen.getByText('mender/core')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /New prompt/ })).toBeVisible()
  })

  it('sorts by a column', async () => {
    await renderLibrary()
    await screen.findByText('mender/core')
    const refs = () =>
      screen
        .getAllByRole('row')
        .slice(1)
        .map((r) => r.querySelector('.font-mono')?.textContent)
    expect(refs()).toEqual(['imbi-assistant/system', 'mender/core'])
    fireEvent.click(screen.getByRole('button', { name: 'Latest' }))
    expect(refs()).toEqual(['imbi-assistant/system', 'mender/core'])
    fireEvent.click(screen.getByRole('button', { name: 'Latest' }))
    expect(refs()).toEqual(['mender/core', 'imbi-assistant/system'])
  })

  it('filters by the search', async () => {
    await renderLibrary()
    await screen.findByText('mender/core')
    fireEvent.change(screen.getByLabelText('Search prompts'), {
      target: { value: 'assistant' },
    })
    expect(screen.queryByText('mender/core')).not.toBeInTheDocument()
    expect(screen.getByText('imbi-assistant/system')).toBeInTheDocument()
  })

  it('opens a prompt from its row, with Back to the list', async () => {
    await renderLibrary()
    await screen.findByText('mender/core')
    fireEvent.click(screen.getByRole('link', { name: /mender\/core/ }))
    expect(
      await screen.findByRole('heading', { name: 'mender/core' }),
    ).toBeInTheDocument()
    expect(window.location.pathname).toBe('/admin/prompts')
    expect(new URLSearchParams(window.location.search).get('prompt')).toBe(
      'mender/core',
    )
    expect(screen.getByRole('link', { name: 'Overview' })).toHaveAttribute(
      'aria-current',
      'page',
    )
    expect(screen.getByRole('link', { name: 'Prompts' })).toHaveAttribute(
      'href',
      '/admin/prompts',
    )
  })

  it('restores the selection and the tab from the URL', async () => {
    await renderLibrary('/admin/prompts?prompt=mender/core&tab=versions')
    expect(
      await screen.findByRole('link', { name: 'Versions' }),
    ).toHaveAttribute('aria-current', 'page')
    expect(await screen.findByText('mender/core@2')).toBeInTheDocument()
  })

  it('keeps the version in the tabs of the prompt, not on the way back', async () => {
    await renderLibrary('/admin/prompts?prompt=mender/core&version=1')
    expect(
      await screen.findByRole('link', { name: 'Versions' }),
    ).toHaveAttribute(
      'href',
      '/admin/prompts?version=1&prompt=mender%2Fcore&tab=versions',
    )
    expect(screen.getByRole('link', { name: 'Prompts' })).toHaveAttribute(
      'href',
      '/admin/prompts',
    )
  })

  it.each([
    ['selects the saved version', false],
    ['leaves the URL alone when a save ends on another page', true],
  ])('%s', async (_name, leave) => {
    const endpoints = await import('@/api/endpoints')
    let finish: (v: ReturnType<typeof version>) => void = () => {}
    vi.mocked(endpoints.createPromptVersion)
      .mockReset()
      .mockReturnValue(
        new Promise((resolve) => {
          finish = resolve
        }),
      )
    await renderLibrary(
      '/admin/prompts?prompt=mender/core&tab=versions&version=1',
    )
    fireEvent.change(await screen.findByLabelText('Temperature'), {
      target: { value: '0.5' },
    })
    fireEvent.change(screen.getByLabelText('Change summary'), {
      target: { value: 'Cooler' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save version' }))
    await waitFor(() =>
      expect(endpoints.createPromptVersion).toHaveBeenCalled(),
    )
    if (leave) {
      fireEvent.click(screen.getByRole('link', { name: 'Prompts' }))
      await screen.findByText('imbi-assistant/system')
    }
    await act(async () => finish(version(3)))
    const shown = () => new URLSearchParams(window.location.search)
    if (!leave) await waitFor(() => expect(shown().get('version')).toBe('3'))
    // The list is read again after the save; then the save is complete.
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)))
    expect(shown().get('version')).toBe(leave ? null : '3')
    expect(shown().get('prompt')).toBe(leave ? null : 'mender/core')
  })

  it('filters by the namespace picked', async () => {
    await renderLibrary()
    await screen.findByText('mender/core')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Namespace' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: /^mender/ }))
    expect(screen.getByText('mender/core')).toBeInTheDocument()
    expect(screen.queryByText('imbi-assistant/system')).not.toBeInTheDocument()
  })

  it('filters by a label', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listPrompts).mockResolvedValue([
      prompt(),
      { ...assistant, labels: [] },
    ])
    await renderLibrary()
    await screen.findByText('mender/core')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Labels' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: /^stable/ }))
    expect(screen.getByText('mender/core')).toBeInTheDocument()
    expect(screen.queryByText('imbi-assistant/system')).not.toBeInTheDocument()
  })

  it('filters by the kind the badges show', async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listPrompts).mockResolvedValue([
      prompt(),
      { ...assistant, kind: 'decision' },
    ])
    await renderLibrary()
    await screen.findByText('mender/core')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Kind' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: /^Decision/ }))
    expect(screen.getByText('imbi-assistant/system')).toBeInTheDocument()
    expect(screen.queryByText('mender/core')).not.toBeInTheDocument()
  })

  it('limits the list to one namespace', async () => {
    await renderLibrary('/admin/prompts', 'mender')
    await screen.findByText('mender/core')
    expect(screen.queryByText('imbi-assistant/system')).not.toBeInTheDocument()
  })

  it('leaves the title to a page that owns it', async () => {
    const { PromptLibrary } = await import('../PromptLibrary')
    window.history.pushState({}, '', '/prompts?prompt=mender/core')
    render(<PromptLibrary showTitle={false} />)
    expect(await screen.findByRole('link', { name: 'Overview' })).toBeVisible()
    expect(screen.queryByRole('heading')).not.toBeInTheDocument()
  })

  it('hides New prompt without prompt:create', async () => {
    auth.user = { is_admin: false, permissions: ['prompt:read'] }
    await renderLibrary()
    await screen.findByText('mender/core')
    expect(
      screen.queryByRole('button', { name: /New prompt/ }),
    ).not.toBeInTheDocument()
  })

  it.each([
    ['acme', false],
    ['other', true],
  ])('checks the role in the prompt organization (%s)', async (org, shown) => {
    const write = ['prompt:create', 'prompt:delete', 'prompt:promote']
    auth.user = {
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: ['prompt:read'] },
        { organization_slug: 'other', permissions: write },
      ],
      // The union of the roles, as the global permissions are.
      permissions: ['prompt:read', ...write],
    }
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.listPrompts).mockResolvedValue([
      prompt({ scope: 'org' }),
    ])
    vi.mocked(endpoints.getPrompt).mockResolvedValue(prompt({ scope: 'org' }))
    await renderLibrary('/prompts?prompt=mender/core', undefined, org)
    await screen.findByRole('heading', { name: 'mender/core' })
    for (const name of ['Delete prompt', 'Promote']) {
      const button = screen.queryByRole('button', { name })
      if (shown) expect(button, name).toBeInTheDocument()
      else expect(button, name).not.toBeInTheDocument()
    }
  })

  it.each([
    [null, 'columns.settings-default-prompts'],
    ['acme', 'columns.prompts'],
  ])('hides a column from the picker (org %s)', async (org, key) => {
    await renderLibrary('/admin/prompts', undefined, org)
    await screen.findByText('mender/core')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Labels' }),
    )
    expect(
      await screen.findByRole('columnheader', { name: /Namespace/ }),
    ).toBeInTheDocument()
    expect(
      screen.queryByRole('columnheader', { name: /Labels/ }),
    ).not.toBeInTheDocument()
    expect(localStorage.setItem).toHaveBeenCalledWith(key, '["labels"]')
  })
})
