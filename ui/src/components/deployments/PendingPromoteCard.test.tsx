import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { render } from '@/test/utils'
import type {
  CurrentReleaseEnvironment,
  DraftReleaseNotesResponse,
  Environment,
  RecentCommit,
} from '@/types'

import { PendingPromoteCard } from './PendingPromoteCard'
import type { PipelineStage } from './pipeline'
import type { DeploymentActions } from './useDeploymentActions'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async () => {
  const actual =
    await vi.importActual<typeof import('@/api/endpoints')>('@/api/endpoints')
  return {
    ...actual,
    draftReleaseNotes: vi.fn(),
    getCommitCheckStatus: vi.fn(),
    getTagFormats: vi.fn().mockResolvedValue([]),
  }
})

vi.mock('sonner', () => ({
  toast: { error: vi.fn(), loading: vi.fn(), success: vi.fn() },
}))

const ENV = {
  label_color: '#C86B5E',
  name: 'Staging',
  slug: 'staging',
  sort_order: 2,
} as unknown as Environment

const UPSTREAM = {
  name: 'Testing',
  slug: 'testing',
  sort_order: 1,
} as unknown as Environment

const TIP: RecentCommit = {
  author: 'gavin',
  authored_at: '2026-06-02T00:00:00Z',
  ci_status: 'unknown',
  message: 'fix: corrected test behavior',
  sha: 'aab005fceed23f3a29acdf8ad89119b0b940c5c7',
  short_sha: 'aab005f',
  url: null,
}

const OLDER: RecentCommit = {
  author: 'gavin',
  authored_at: '2026-06-01T00:00:00Z',
  ci_status: 'unknown',
  message: 'feat: an earlier change',
  sha: 'bbb222bbb222bbb222bbb222bbb222bbb222bbb2',
  short_sha: 'bbb222b',
  url: null,
}

const UPSTREAM_CURRENT: CurrentReleaseEnvironment = {
  ci_status: null,
  current_status: 'success',
  environment: { name: 'testing', slug: 'testing' },
  external_run_url: null,
  last_event_at: '2026-06-02T00:00:00Z',
  release: { committish: TIP.sha, tag: null },
}

const STAGE: PipelineStage = {
  current: null,
  currentHistoryEntry: null,
  env: ENV,
  kind: 'promote',
  latestTag: '0.1.13',
  pendingCommits: [TIP, OLDER],
  pendingReleases: [],
  promotableCommits: [TIP, OLDER],
  recentReleases: [],
  upstream: UPSTREAM,
  upstreamCurrent: UPSTREAM_CURRENT,
}

const makeActions = (): DeploymentActions => ({
  deploy: vi.fn(),
  deployPending: false,
  deployPendingSha: null,
  promote: vi.fn(),
  promotePending: false,
})

function renderCard(actions = makeActions(), stage: PipelineStage = STAGE) {
  render(
    <PendingPromoteCard
      accent={null}
      actions={actions}
      canTrigger
      orgSlug="acme"
      projectId="p1"
      stage={stage}
    />,
  )
  return actions
}

const promoteButton = () =>
  screen.getByRole('button', { name: /& deploy to staging/i })

describe('PendingPromoteCard — failing CI on the commit being tagged', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.getTagFormats).mockResolvedValue([])
    vi.mocked(endpoints.draftReleaseNotes).mockResolvedValue({
      bump: 'patch',
      commits_considered: 2,
      degraded: false,
      notes_markdown: '### Fixed\n- Corrected test behavior',
      reasoning: 'a fix landed',
      version: '0.1.14',
    })
    vi.mocked(endpoints.getCommitCheckStatus).mockResolvedValue({
      ci_status: 'fail',
      committish: TIP.short_sha,
    })
  })

  it('warns and holds the promote until it is acknowledged', async () => {
    renderCard()
    await waitFor(() => {
      expect(screen.getByText(/CI failed for aab005f/)).toBeInTheDocument()
    })
    expect(promoteButton()).toBeDisabled()
  })

  it('carries the acknowledgement into the promote request', async () => {
    // Regression guard: this card dispatches through
    // ``useDeploymentActions``, whose ``acknowledgeCiFailure`` defaults to
    // false. Forgetting it here enables the button off local state while
    // the request still says the failure was never acknowledged, and the
    // API rightly answers 409.
    const user = userEvent.setup()
    const actions = renderCard()
    await waitFor(() => {
      expect(screen.getByText(/CI failed for aab005f/)).toBeInTheDocument()
    })
    await user.click(screen.getByRole('checkbox', { name: /Promote anyway/i }))
    await waitFor(() => {
      expect(promoteButton()).not.toBeDisabled()
    })
    await user.click(promoteButton())
    expect(actions.promote).toHaveBeenCalledWith(
      expect.objectContaining({
        acknowledgeCiFailure: true,
        sha: TIP.sha,
        toEnvironment: 'staging',
      }),
    )
  })

  it('reports no acknowledgement when the commit is green', async () => {
    const user = userEvent.setup()
    vi.mocked(endpoints.getCommitCheckStatus).mockResolvedValue({
      ci_status: 'pass',
      committish: TIP.short_sha,
    })
    const actions = renderCard()
    await waitFor(() => {
      expect(screen.getByDisplayValue('0.1.14')).toBeInTheDocument()
    })
    expect(screen.queryByText(/CI failed/)).not.toBeInTheDocument()
    await user.click(promoteButton())
    expect(actions.promote).toHaveBeenCalledWith(
      expect.objectContaining({ acknowledgeCiFailure: false }),
    )
  })

  it('drops the acknowledgement when another commit is selected', async () => {
    const user = userEvent.setup()
    renderCard()
    await waitFor(() => {
      expect(screen.getByText(/CI failed for aab005f/)).toBeInTheDocument()
    })
    await user.click(screen.getByRole('checkbox', { name: /Promote anyway/i }))
    await user.click(screen.getByText('feat: an earlier change'))
    await waitFor(() => {
      expect(
        screen.getByRole('checkbox', { name: /Promote anyway/i }),
      ).not.toBeChecked()
    })
    expect(promoteButton()).toBeDisabled()
  })
})

describe('PendingPromoteCard — tag formats and first promotes', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.getTagFormats).mockResolvedValue([])
    vi.mocked(endpoints.getCommitCheckStatus).mockResolvedValue({
      ci_status: 'pass',
      committish: TIP.short_sha,
    })
  })

  it('drafts from the synced history when the project has no tag yet', async () => {
    vi.mocked(endpoints.draftReleaseNotes).mockResolvedValue({
      bump: 'minor',
      commits_considered: 2,
      degraded: false,
      notes_markdown: '## First',
      reasoning: 'initial',
      version: '2026.09.17',
    })
    renderCard(makeActions(), { ...STAGE, latestTag: null })
    await waitFor(() => {
      expect(endpoints.draftReleaseNotes).toHaveBeenCalledWith('acme', 'p1', {
        base_sha: '',
        head_sha: TIP.sha,
        last_tag: null,
      })
    })
    await waitFor(() => {
      expect(screen.getByDisplayValue('2026.09.17')).toBeInTheDocument()
    })
  })

  it('replaces the saved draft only when the user regenerates', async () => {
    vi.mocked(endpoints.draftReleaseNotes).mockResolvedValue({
      bump: 'patch',
      commits_considered: 2,
      degraded: false,
      notes_markdown: '## Notes',
      reasoning: 'a fix landed',
      version: '0.1.14',
    })
    const user = userEvent.setup()
    renderCard()
    await screen.findByDisplayValue('0.1.14')
    const request = {
      base_sha: '0.1.13',
      head_sha: TIP.sha,
      last_tag: '0.1.13',
    }
    expect(endpoints.draftReleaseNotes).toHaveBeenCalledTimes(1)
    expect(endpoints.draftReleaseNotes).toHaveBeenLastCalledWith(
      'acme',
      'p1',
      request,
    )

    await user.click(
      screen.getByRole('button', { name: /regenerate with ai/i }),
    )
    expect(endpoints.draftReleaseNotes).toHaveBeenCalledTimes(2)
    expect(endpoints.draftReleaseNotes).toHaveBeenLastCalledWith('acme', 'p1', {
      ...request,
      regenerate: true,
    })
  })

  const runningTag = (tag: string, tagSynced: boolean): PipelineStage => ({
    ...STAGE,
    current: {
      ...UPSTREAM_CURRENT,
      environment: { name: 'staging', slug: 'staging' },
      release: { committish: OLDER.sha, tag },
    },
    currentHistoryEntry: {
      ci_status: 'pass',
      notes_markdown: null,
      published_at: '2026-06-01T00:00:00Z',
      sha: OLDER.sha,
      short_sha: OLDER.short_sha,
      tag,
      tag_synced: tagSynced,
    },
    latestTag: null,
  })

  it('does not compare from a running tag that was never pushed', async () => {
    vi.mocked(endpoints.draftReleaseNotes).mockResolvedValue({
      bump: 'minor',
      commits_considered: 2,
      degraded: false,
      notes_markdown: '## First',
      reasoning: 'initial',
      version: '0.1.0',
    })
    renderCard(makeActions(), runningTag('2.69.1', false))
    await waitFor(() => {
      expect(endpoints.draftReleaseNotes).toHaveBeenCalledWith('acme', 'p1', {
        base_sha: '',
        head_sha: TIP.sha,
        last_tag: null,
      })
    })
  })

  it('bumps from a pushed running tag that is not semver', async () => {
    vi.mocked(endpoints.draftReleaseNotes).mockResolvedValue({
      bump: 'patch',
      commits_considered: 2,
      degraded: false,
      notes_markdown: '## Notes',
      reasoning: 'a fix landed',
      version: 'REL-43',
    })
    renderCard(makeActions(), runningTag('REL-42', true))
    await waitFor(() => {
      expect(endpoints.draftReleaseNotes).toHaveBeenCalledWith('acme', 'p1', {
        base_sha: 'REL-42',
        head_sha: TIP.sha,
        last_tag: 'REL-42',
      })
    })
  })

  it('accepts a calver tag when the project type allows it', async () => {
    vi.mocked(endpoints.getTagFormats).mockResolvedValue([
      {
        label: 'Calendar versioning',
        pattern: '^\\d{4}([.-])\\d{1,2}\\1\\d{1,2}(?:[.-]\\w+)?$',
      },
    ])
    vi.mocked(endpoints.draftReleaseNotes).mockResolvedValue({
      bump: 'patch',
      commits_considered: 2,
      degraded: false,
      notes_markdown: '## Notes',
      reasoning: 'a fix landed',
      version: '0.1.14',
    })
    const user = userEvent.setup()
    const actions = renderCard()
    // The semver draft does not fit the policy, so the form says so.
    await waitFor(() => {
      expect(
        screen.getByText('Use a Calendar versioning tag, e.g. 2026.09.17-0'),
      ).toBeInTheDocument()
    })
    expect(promoteButton()).toBeDisabled()
    const tagInput = screen.getByPlaceholderText('vX.Y.Z')
    await user.clear(tagInput)
    await user.type(tagInput, '2026.09.17-0')
    expect(screen.queryByText(/Use a /)).not.toBeInTheDocument()
    await waitFor(() => {
      expect(promoteButton()).toBeEnabled()
    })
    await user.click(promoteButton())
    expect(actions.promote).toHaveBeenCalledWith(
      expect.objectContaining({ tag: '2026.09.17-0' }),
    )
  })
})

describe('PendingPromoteCard — selecting another commit', () => {
  const draftOf = (
    version: string,
    notes: string,
  ): DraftReleaseNotesResponse => ({
    bump: 'patch',
    commits_considered: 1,
    degraded: false,
    notes_markdown: notes,
    reasoning: 'a fix landed',
    version,
  })
  const TIP_DRAFT = draftOf('0.2.0', 'Notes for the tip')
  const OLDER_DRAFT = draftOf('0.1.14', 'Notes for the older commit')

  const notesField = () => screen.getByLabelText('Release notes')
  const tagField = () => screen.getByPlaceholderText('vX.Y.Z')
  const selectOlder = (user: ReturnType<typeof userEvent.setup>) =>
    user.click(screen.getByText('feat: an earlier change'))

  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.getTagFormats).mockResolvedValue([])
    vi.mocked(endpoints.getCommitCheckStatus).mockResolvedValue({
      ci_status: 'pass',
      committish: TIP.short_sha,
    })
    vi.mocked(endpoints.draftReleaseNotes).mockImplementation(
      async (_org, _project, body) =>
        body.head_sha === TIP.sha ? TIP_DRAFT : OLDER_DRAFT,
    )
  })

  it('drafts the tag and notes again for that commit', async () => {
    const user = userEvent.setup()
    const actions = renderCard()
    await waitFor(() => expect(notesField()).toHaveValue('Notes for the tip'))

    await selectOlder(user)

    await waitFor(() =>
      expect(notesField()).toHaveValue('Notes for the older commit'),
    )
    expect(tagField()).toHaveValue('0.1.14')
    await waitFor(() => expect(promoteButton()).toBeEnabled())
    await user.click(promoteButton())
    expect(actions.promote).toHaveBeenCalledWith(
      expect.objectContaining({
        notes: 'Notes for the older commit',
        sha: OLDER.sha,
        tag: '0.1.14',
      }),
    )
  })

  it('keeps a tag and notes the user edited', async () => {
    const user = userEvent.setup()
    renderCard()
    await waitFor(() => expect(notesField()).toHaveValue('Notes for the tip'))
    await user.clear(tagField())
    await user.type(tagField(), '9.9.9')
    await user.clear(notesField())
    await user.type(notesField(), 'My own words')

    let resolveOlder!: (draft: DraftReleaseNotesResponse) => void
    vi.mocked(endpoints.draftReleaseNotes).mockReturnValue(
      new Promise((resolve) => {
        resolveOlder = resolve
      }),
    )
    await selectOlder(user)

    // Still on screen, not behind the drafting placeholder.
    expect(notesField()).toHaveValue('My own words')
    resolveOlder(OLDER_DRAFT)
    // The hint line shows that the new draft did arrive.
    await waitFor(() => expect(screen.getByText('0.1.14')).toBeInTheDocument())
    expect(tagField()).toHaveValue('9.9.9')
    expect(notesField()).toHaveValue('My own words')
  })

  it('ignores a slower reply for a commit no longer selected', async () => {
    const user = userEvent.setup()
    let resolveTip!: (draft: DraftReleaseNotesResponse) => void
    vi.mocked(endpoints.draftReleaseNotes).mockImplementation(
      (_org, _project, body) =>
        body.head_sha === TIP.sha
          ? new Promise((resolve) => {
              resolveTip = resolve
            })
          : Promise.resolve(OLDER_DRAFT),
    )
    renderCard()
    await waitFor(() =>
      expect(endpoints.draftReleaseNotes).toHaveBeenCalledTimes(1),
    )
    await selectOlder(user)
    await waitFor(() =>
      expect(notesField()).toHaveValue('Notes for the older commit'),
    )

    await act(async () => resolveTip(TIP_DRAFT))

    expect(notesField()).toHaveValue('Notes for the older commit')
    expect(tagField()).toHaveValue('0.1.14')
  })

  it('drops the old notes and holds the promote while it drafts', async () => {
    const user = userEvent.setup()
    renderCard()
    await waitFor(() => expect(promoteButton()).toBeEnabled())

    vi.mocked(endpoints.draftReleaseNotes).mockReturnValue(
      new Promise(() => {}),
    )
    await selectOlder(user)

    expect(
      screen.getByText(/Imbi Assistant is drafting release notes/),
    ).toBeInTheDocument()
    expect(tagField()).toHaveValue('')
    expect(promoteButton()).toBeDisabled()
  })

  it('does not fall back to the old notes when the draft fails', async () => {
    const user = userEvent.setup()
    renderCard()
    await waitFor(() => expect(notesField()).toHaveValue('Notes for the tip'))

    vi.mocked(endpoints.draftReleaseNotes).mockRejectedValue(new Error('boom'))
    await selectOlder(user)

    await waitFor(() => expect(notesField()).toHaveValue(''))
    expect(tagField()).toHaveValue('')
  })

  it('does not bring back the old draft when the reset draft fails', async () => {
    const user = userEvent.setup()
    renderCard()
    await waitFor(() => expect(notesField()).toHaveValue('Notes for the tip'))
    await selectOlder(user)
    await waitFor(() =>
      expect(notesField()).toHaveValue('Notes for the older commit'),
    )
    await user.type(notesField(), ' plus an edit')

    vi.mocked(endpoints.draftReleaseNotes).mockRejectedValue(new Error('boom'))
    await user.click(screen.getByRole('button', { name: 'Reset' }))

    await waitFor(() => expect(notesField()).toHaveValue(''))
    expect(tagField()).toHaveValue('')
  })

  it('drafts for the tip again on reset', async () => {
    const user = userEvent.setup()
    renderCard()
    await waitFor(() => expect(notesField()).toHaveValue('Notes for the tip'))
    await selectOlder(user)
    await waitFor(() =>
      expect(notesField()).toHaveValue('Notes for the older commit'),
    )
    await user.type(notesField(), ' plus an edit')

    await user.click(screen.getByRole('button', { name: 'Reset' }))

    await waitFor(() => expect(notesField()).toHaveValue('Notes for the tip'))
    expect(tagField()).toHaveValue('0.2.0')
  })
})
