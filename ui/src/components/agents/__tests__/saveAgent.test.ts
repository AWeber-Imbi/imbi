import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'

import { draftFromAgent, emptyDraft } from '../agentDraft'
import { AgentSaveError, saveAgent } from '../saveAgent'
import { agent, promptVersion } from './fixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createAgent: vi.fn(),
  createPrompt: vi.fn(),
  createPromptVersion: vi.fn(),
  getPrompt: vi.fn(),
  setPromptLabel: vi.fn(),
  updateAgent: vi.fn(),
}))

const calls: string[] = []

/** A prompt whose stable label points at `version`. */
function stablePrompt(version: null | number) {
  const labels =
    version === null
      ? []
      : [{ name: 'stable', updated_at: '', updated_by: '', version }]
  return { labels } as unknown as Awaited<
    ReturnType<typeof endpoints.getPrompt>
  >
}

const REFUSED = new ApiError(403, 'Forbidden', {
  detail: {
    error: 'owner_team_forbidden',
    message:
      'Only an admin or a member of the owner team can give an agent to that team',
  },
})

function fail(name: string, error: unknown) {
  return () => {
    calls.push(name)
    return Promise.reject(error)
  }
}

function record(name: string, value: unknown) {
  return () => {
    calls.push(name)
    return Promise.resolve(value)
  }
}

describe('saveAgent', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    calls.length = 0
    vi.mocked(endpoints.createPromptVersion).mockImplementation(
      record('createPromptVersion', promptVersion({ n: 4 })),
    )
    vi.mocked(endpoints.createPrompt).mockImplementation(
      record('createPrompt', { latest_version: 1 }),
    )
    vi.mocked(endpoints.setPromptLabel).mockImplementation(
      record('setPromptLabel', {}),
    )
    // By default the prompt has no stable label to move back to.
    vi.mocked(endpoints.getPrompt).mockResolvedValue(stablePrompt(null))
    vi.mocked(endpoints.updateAgent).mockImplementation(
      record('updateAgent', agent()),
    )
    vi.mocked(endpoints.createAgent).mockImplementation(
      record('createAgent', agent()),
    )
  })

  it('writes the prompt version, moves stable, then updates the agent', async () => {
    const existing = agent({ prompt_ref: 'agents/acme.mender@stable' })
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.system = 'You fix bugs carefully.'

    const result = await saveAgent({
      baseline,
      draft,
      existing,
      orgSlug: 'acme',
    })

    expect(calls).toEqual([
      'createPromptVersion',
      'setPromptLabel',
      'updateAgent',
    ])
    expect(result.promptVersion).toBe(4)
    expect(endpoints.setPromptLabel).toHaveBeenCalledWith(
      'agents',
      'acme.mender',
      'stable',
      4,
      'acme',
    )
    const [ns, slug, body] = vi.mocked(endpoints.createPromptVersion).mock
      .calls[0]
    expect([ns, slug]).toEqual(['agents', 'acme.mender'])
    expect(body.system).toBe('You fix bugs carefully.')
    expect(body.model).toBe('claude-sonnet')
    // Content that the agent editor does not show is kept.
    expect(body.messages).toEqual(baseline.messages)
    // Retired sampling keys are dropped.
    expect(body.params).toEqual({
      effort: 'high',
      max_tokens: 8192,
      stop_sequences: ['END'],
    })
    const [, agentSlug, doc] = vi.mocked(endpoints.updateAgent).mock.calls[0]
    expect(agentSlug).toBe('mender')
    expect(doc.prompt_ref).toBe('agents/acme.mender@stable')
    expect(doc.prompt_version).toBe(4)
    expect(doc.version_summary).toBe('prompt v4')
  })

  it('declares the variables that a runner gives the prompt', async () => {
    const existing = agent()
    const baseline = {
      ...promptVersion(),
      variable_schema: {
        team: { required: true, type: 'str' as const },
      },
    }
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.system = 'You work for {{ organization }} on {{ task }}.'

    await saveAgent({ baseline, draft, existing, orgSlug: 'acme' })

    const body = vi.mocked(endpoints.createPromptVersion).mock.calls[0][2]
    expect(Object.keys(body.variable_schema ?? {}).sort()).toEqual([
      'agent',
      'organization',
      'project_slug',
      'task',
      'team',
    ])
  })

  it('stores the model parameters under the prompt params keys', async () => {
    const existing = agent()
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.effort = 'max'
    draft.prompt.params.promptCaching = { on: true, value: '1h' }

    await saveAgent({ baseline, draft, existing, orgSlug: 'acme' })

    const body = vi.mocked(endpoints.createPromptVersion).mock.calls[0][2]
    expect(body.params).toEqual({
      effort: 'max',
      max_tokens: 8192,
      prompt_cache_ttl: '1h',
      stop_sequences: ['END'],
    })
  })

  it('stores no effort for a model that is not Claude', async () => {
    const existing = agent()
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.effort = null
    draft.prompt.model = 'gpt'

    await saveAgent({ baseline, draft, existing, orgSlug: 'acme' })

    const body = vi.mocked(endpoints.createPromptVersion).mock.calls[0][2]
    expect(body.params).toEqual({ max_tokens: 8192, stop_sequences: ['END'] })
  })

  it('skips the prompt when only agent fields change', async () => {
    const existing = agent()
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.slackChannel = '#new'

    await saveAgent({ baseline, draft, existing, orgSlug: 'acme' })

    expect(calls).toEqual(['updateAgent'])
    const doc = vi.mocked(endpoints.updateAgent).mock.calls[0][2]
    expect(doc.prompt_ref).toBe('agents/mender@stable')
    expect(doc.prompt_version).toBe(7)
    expect(doc.version_summary).toBe('Changed Slack channel')
  })

  it('records the loaded prompt version when the agent has none', async () => {
    const existing = agent({ prompt_version: null })
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.slackChannel = '#new'

    await saveAgent({ baseline, draft, existing, orgSlug: 'acme' })

    const doc = vi.mocked(endpoints.updateAgent).mock.calls[0][2]
    expect(doc.prompt_version).toBe(2)
  })

  it('creates the prompt when it does not exist yet', async () => {
    vi.mocked(endpoints.createPromptVersion).mockImplementation(
      fail('createPromptVersion', new ApiError(404, 'Not Found')),
    )
    const draft = {
      ...emptyDraft(),
      name: 'Herald',
      slug: 'herald',
      team: 'platform',
    }
    draft.prompt.system = 'Announce releases.'

    await saveAgent({ baseline: null, draft, existing: null, orgSlug: 'acme' })

    expect(calls).toEqual([
      'createPromptVersion',
      'createPrompt',
      'setPromptLabel',
      'createAgent',
    ])
    const created = vi.mocked(endpoints.createPrompt).mock.calls[0][0]
    expect(created).toMatchObject({
      default_label: 'stable',
      kind: 'generative',
      namespace: 'agents',
      slug: 'acme.herald',
    })
    expect(endpoints.setPromptLabel).toHaveBeenCalledWith(
      'agents',
      'acme.herald',
      'stable',
      1,
      'acme',
    )
    const doc = vi.mocked(endpoints.createAgent).mock.calls[0][1]
    expect(doc).toMatchObject({
      enabled: true,
      name: 'Herald',
      prompt_ref: 'agents/acme.herald@stable',
      prompt_version: 1,
      slug: 'herald',
      team: 'platform',
    })
  })

  it('leaves prompt_ref unset for a new agent with no prompt', async () => {
    const draft = {
      ...emptyDraft(),
      name: 'Herald',
      slug: 'herald',
      team: 'platform',
    }
    await saveAgent({ baseline: null, draft, existing: null, orgSlug: 'acme' })
    expect(calls).toEqual(['createAgent'])
    expect(
      vi.mocked(endpoints.createAgent).mock.calls[0][1].prompt_ref,
    ).toBeNull()
  })

  it('keeps using the stored prompt after the agent slug changes', async () => {
    const existing = agent({ prompt_ref: 'agents/acme.old-name@stable' })
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.model = 'claude-haiku'

    await saveAgent({ baseline, draft, existing, orgSlug: 'acme' })

    expect(vi.mocked(endpoints.createPromptVersion).mock.calls[0][1]).toBe(
      'acme.old-name',
    )
    expect(vi.mocked(endpoints.updateAgent).mock.calls[0][2].prompt_ref).toBe(
      'agents/acme.old-name@stable',
    )
  })

  it('moves an unscoped agent prompt to the organization on change', async () => {
    const existing = agent({ prompt_ref: 'agents/mender@stable' })
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.model = 'claude-haiku'

    await saveAgent({ baseline, draft, existing, orgSlug: 'acme' })

    expect(vi.mocked(endpoints.createPromptVersion).mock.calls[0][1]).toBe(
      'acme.mender',
    )
    expect(endpoints.setPromptLabel).toHaveBeenCalledWith(
      'agents',
      'acme.mender',
      'stable',
      4,
      'acme',
    )
    expect(vi.mocked(endpoints.updateAgent).mock.calls[0][2].prompt_ref).toBe(
      'agents/acme.mender@stable',
    )
  })

  it('keeps a stored prompt in another namespace', async () => {
    const existing = agent({ prompt_ref: 'shared/triage@stable' })
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.model = 'claude-haiku'

    await saveAgent({ baseline, draft, existing, orgSlug: 'acme' })

    const [ns, slug] = vi.mocked(endpoints.createPromptVersion).mock.calls[0]
    expect([ns, slug]).toEqual(['shared', 'triage'])
    expect(vi.mocked(endpoints.updateAgent).mock.calls[0][2].prompt_ref).toBe(
      'shared/triage@stable',
    )
  })

  it('does not create a missing prompt in another namespace', async () => {
    vi.mocked(endpoints.createPromptVersion).mockImplementation(
      fail('createPromptVersion', new ApiError(404, 'Not Found')),
    )
    const existing = agent({ prompt_ref: 'shared/triage@stable' })
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.model = 'claude-haiku'

    const error = await saveAgent({
      baseline,
      draft,
      existing,
      orgSlug: 'acme',
    }).catch((e: unknown) => e)

    expect((error as AgentSaveError).step).toBe('prompt-version')
    expect(calls).toEqual(['createPromptVersion'])
  })

  it('stops before the agent write when the label move fails', async () => {
    vi.mocked(endpoints.setPromptLabel).mockImplementation(
      fail(
        'setPromptLabel',
        new ApiError(403, 'Forbidden', { detail: 'Missing prompt:promote' }),
      ),
    )
    const existing = agent()
    const baseline = promptVersion()
    const draft = draftFromAgent(existing, baseline)
    draft.prompt.system = 'Changed'

    const error = await saveAgent({
      baseline,
      draft,
      existing,
      orgSlug: 'acme',
    }).catch((e: unknown) => e)

    expect(error).toBeInstanceOf(AgentSaveError)
    expect((error as AgentSaveError).step).toBe('prompt-label')
    expect((error as AgentSaveError).message).toBe(
      'Saved prompt version 4, but could not move the stable label to it: Missing prompt:promote. The agent was not saved.',
    )
    expect(calls).toEqual(['createPromptVersion', 'setPromptLabel'])
  })

  it('stops before the label move when the version write fails', async () => {
    vi.mocked(endpoints.createPromptVersion).mockImplementation(
      fail(
        'createPromptVersion',
        new ApiError(422, 'Unprocessable', {
          detail: "AI model 'x' is disabled",
        }),
      ),
    )
    const existing = agent()
    const draft = draftFromAgent(existing, promptVersion())
    draft.prompt.model = 'x'

    const error = await saveAgent({
      baseline: promptVersion(),
      draft,
      existing,
      orgSlug: 'acme',
    }).catch((e: unknown) => e)

    expect((error as AgentSaveError).step).toBe('prompt-version')
    expect((error as AgentSaveError).message).toContain('Nothing was saved')
    expect(calls).toEqual(['createPromptVersion'])
  })

  it('reports an agent write failure after the prompt was saved', async () => {
    vi.mocked(endpoints.updateAgent).mockImplementation(
      fail(
        'updateAgent',
        new ApiError(422, 'Unprocessable', { detail: "Team 'x' not found" }),
      ),
    )
    const existing = agent()
    const draft = draftFromAgent(existing, promptVersion())
    draft.prompt.system = 'Changed'

    const error = await saveAgent({
      baseline: promptVersion(),
      draft,
      existing,
      orgSlug: 'acme',
    }).catch((e: unknown) => e)

    expect((error as AgentSaveError).step).toBe('agent')
    expect((error as AgentSaveError).message).toBe(
      "Saved prompt version 4 and moved stable to it, but could not save the agent: Team 'x' not found.",
    )
  })

  it('moves stable back when the agent write is refused', async () => {
    vi.mocked(endpoints.getPrompt).mockResolvedValue(stablePrompt(2))
    vi.mocked(endpoints.updateAgent).mockImplementation(
      fail('updateAgent', REFUSED),
    )
    const existing = agent()
    const draft = draftFromAgent(existing, promptVersion())
    draft.prompt.system = 'Changed'

    const error = await saveAgent({
      baseline: promptVersion(),
      draft,
      existing,
      orgSlug: 'acme',
    }).catch((e: unknown) => e)

    expect((error as AgentSaveError).step).toBe('agent')
    expect(calls).toEqual([
      'createPromptVersion',
      'setPromptLabel',
      'updateAgent',
      'setPromptLabel',
    ])
    expect(vi.mocked(endpoints.setPromptLabel).mock.calls[1]).toEqual([
      'agents',
      'acme.mender',
      'stable',
      2,
      'acme',
    ])
    expect((error as AgentSaveError).message).toMatch(
      /could not save the agent: .*\. Moved stable back to version 2\.$/,
    )
  })

  it('says so when stable cannot move back', async () => {
    vi.mocked(endpoints.getPrompt).mockResolvedValue(stablePrompt(2))
    vi.mocked(endpoints.updateAgent).mockImplementation(
      fail('updateAgent', REFUSED),
    )
    // The move to the new version works; the move back fails.
    vi.mocked(endpoints.setPromptLabel).mockImplementation((...args) =>
      args[3] === 4
        ? record('setPromptLabel', {})()
        : fail(
            'setPromptLabel',
            new ApiError(503, 'Unavailable', { detail: 'Try again' }),
          )(),
    )
    const existing = agent()
    const draft = draftFromAgent(existing, promptVersion())
    draft.prompt.system = 'Changed'

    const error = await saveAgent({
      baseline: promptVersion(),
      draft,
      existing,
      orgSlug: 'acme',
    }).catch((e: unknown) => e)

    expect((error as AgentSaveError).message).toMatch(
      /Could not move stable back to version 2: Try again\.$/,
    )
  })

  it('keeps stable on version 1 of a prompt that the save created', async () => {
    vi.mocked(endpoints.createPromptVersion).mockImplementation(
      fail('createPromptVersion', new ApiError(404, 'Not Found')),
    )
    vi.mocked(endpoints.createAgent).mockImplementation(
      fail('createAgent', REFUSED),
    )
    const draft = {
      ...emptyDraft(),
      name: 'Herald',
      slug: 'herald',
      team: 'platform',
    }
    draft.prompt.system = 'Announce releases.'

    const error = await saveAgent({
      baseline: null,
      draft,
      existing: null,
      orgSlug: 'acme',
    }).catch((e: unknown) => e)

    expect((error as AgentSaveError).step).toBe('agent')
    expect(endpoints.getPrompt).not.toHaveBeenCalled()
    expect(calls).toEqual([
      'createPromptVersion',
      'createPrompt',
      'setPromptLabel',
      'createAgent',
    ])
  })

  it('sends the tools with the agent', async () => {
    const existing = agent()
    const draft = draftFromAgent(existing, promptVersion())
    draft.tools = {
      'github.read_file': {
        approval: true,
        environments: null,
        rate_limit: null,
      },
    }
    await saveAgent({
      baseline: promptVersion(),
      draft,
      existing,
      orgSlug: 'acme',
    })
    expect(endpoints.updateAgent).toHaveBeenCalledWith(
      'acme',
      'mender',
      expect.objectContaining({
        tools: draft.tools,
        version_summary: 'Changed tools',
      }),
    )
  })
})
