import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { cleanup, render, screen, within } from '@/test/utils'
import type { Ticket } from '@/types'

import { ConversationTab } from '../ConversationTab'
import { noteOf, systemText } from '../taskText'
import { TrajectoryTab } from '../TrajectoryTab'
import { event, task } from './taskFixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: () => false,
}))

vi.mock('@/api/endpoints', async (original) => ({
  ...(await original<typeof import('@/api/endpoints')>()),
  listOrganizationMembers: vi.fn(() =>
    Promise.resolve([
      { display_name: 'Jenn F', email: 'jenn@example.com', is_active: true },
      { display_name: 'Tom K', email: 'tom@example.com', is_active: true },
      { display_name: 'Juan B', email: 'juan@example.com', is_active: true },
    ]),
  ),
}))

const names: Record<string, string> = {
  'jenn@example.com': 'Jenn F',
  'juan@example.com': 'Juan B',
  'tom@example.com': 'Tom K',
}
const nameOf = (id: string) => names[id] ?? id

const NOTE = 'PR #397 needs review, merge and a release.'

const LOG = [
  event(
    1,
    'turn',
    { body: 'fix it' },
    { actor_id: 'dev', actor_kind: 'human' },
  ),
  event(2, 'turn', { body: 'fixed' }),
  event(
    3,
    'assignee.changed',
    { from: 'jenn@example.com', note: NOTE, to: 'tom@example.com' },
    { actor_id: 'jenn@example.com', actor_kind: 'human', channel: 'web' },
  ),
]

function trajectoryRow(text: string): HTMLElement {
  const grid = screen.getByRole('grid', { name: 'Trajectory' })
  const row = within(grid)
    .getAllByRole('row')
    .find((r) => r.textContent?.includes(text))
  if (!row) throw new Error(`no row with ${text}`)
  return row
}

describe('hand-off events', () => {
  beforeEach(() => {
    vi.mocked(window.localStorage.getItem).mockReturnValue(null)
  })
  afterEach(() => {
    cleanup()
  })

  it('names the target of a hand-off', () => {
    expect(
      systemText(
        event(1, 'assignee.changed', {
          from: 'jenn@example.com',
          to: 'tom@example.com',
        }),
        nameOf,
      ),
    ).toBe('Assigned to Tom K')
    expect(
      systemText(
        event(2, 'assignee.changed', { from: 'x@example.com', to: 'y@x.io' }),
        nameOf,
      ),
    ).toBe('Assigned to y@x.io')
    expect(
      systemText(
        event(3, 'handed_off', {
          from: { agent_id: 'agt-1', kind: 'agent' },
          to: { assignee: 'jenn@example.com', kind: 'person' },
        }),
        nameOf,
      ),
    ).toBe('Handed to Jenn F')
  })

  it('reads a hand-off to the holder as a reminder', () => {
    const side = { assignee: 'tom@example.com', kind: 'person' }
    expect(
      systemText(
        event(1, 'handed_off', { from: side, note: 'ping', to: side }),
        nameOf,
      ),
    ).toBe('Reminded Tom K')
  })

  it('says who decided a stage, and marks an override', () => {
    const decided = { decision: 'yes', note: 'Ada is away', stage: 'review' }
    const override = event(1, 'stage.decided', { ...decided, override: true })
    expect(systemText(override, nameOf)).toBe('Override: Yes to review')
    expect(noteOf(override)).toBe('Ada is away')
    expect(systemText(event(2, 'stage.decided', decided), nameOf)).toBe(
      'Yes to review',
    )
  })

  it('says where a fact moved the ticket, and past which gates', () => {
    const observed = {
      fact: 'deployed:production',
      from: 'build',
      gates: ['review'],
      record_only: true,
      to: null,
    }
    expect(systemText(event(1, 'stage.observed', observed), nameOf)).toBe(
      'Build → the end: the work is deployed to production. No decision yet for review. Only recorded',
    )
    expect(
      systemText(
        event(2, 'stage.observed', {
          ...observed,
          fallback: true,
          gates: [],
          record_only: false,
        }),
        nameOf,
      ),
    ).toBe('Build → the end: the stage does not apply to its projects')
  })

  it('says when a rollback moved the ticket back', () => {
    const observed = {
      fact: 'deployed:production',
      from: 'verify',
      gates: [],
      rollback: true,
      to: 'production',
    }
    expect(systemText(event(1, 'stage.observed', observed), nameOf)).toBe(
      'Verify → Production: a rollback, the work is not deployed to production now',
    )
    expect(
      systemText(
        event(1, 'stage.observed', { ...observed, record_only: true }),
        nameOf,
      ),
    ).toBe(
      'Verify → Production: a rollback, the work is not deployed to production now. Only recorded',
    )
  })

  it('says what became of a promotion', () => {
    const promotion = {
      environment: 'production',
      from_environment: 'staging',
      reason: null,
      sha: 'abcdef1234',
      status: 'queued',
    }
    expect(systemText(event(1, 'stage.promotion', promotion), nameOf)).toBe(
      'Imbi promotes abcdef1 from staging to production',
    )
    expect(
      systemText(
        event(2, 'stage.promotion', {
          ...promotion,
          reason: 'CI fails on abcdef1',
          status: 'held',
        }),
        nameOf,
      ),
    ).toBe('The promotion to production waits: CI fails on abcdef1')
    expect(
      systemText(
        event(3, 'stage.promotion', { ...promotion, status: 'reviewing' }),
        nameOf,
      ),
    ).toBe('An agent reviews abcdef1 before Imbi ships it')
    expect(
      systemText(
        event(4, 'stage.promotion', {
          ...promotion,
          reason: 'Adds a setting.',
          status: 'declined',
        }),
        nameOf,
      ),
    ).toBe(
      'The review agent declined the promotion to production, so a person must ship it: Adds a setting.',
    )
  })

  it('says what Imbi did after checks failed', () => {
    const failed = {
      action: 'hold',
      checks: [{ name: 'error-rate' }, { name: 'latency' }],
      environment: 'production',
      stopped: false,
      to: 'build',
    }
    expect(systemText(event(1, 'stage.check_failed', failed), nameOf)).toBe(
      'Checks failed after the deploy to production: error-rate, latency. The ticket goes back to Build.',
    )
    expect(
      systemText(
        event(2, 'stage.check_failed', {
          ...failed,
          action: 'rollback',
          stopped: true,
          to: null,
        }),
        nameOf,
      ),
    ).toBe(
      'Checks failed after the deploy to production: error-rate, latency. Imbi rolls back production. Checks failed too many times, so a person decides.',
    )
  })

  it('says what became of a release', () => {
    const release = {
      environment: '',
      from_environment: '',
      reason: null,
      sha: 'abcdef1234',
      status: 'queued',
    }
    expect(systemText(event(1, 'stage.promotion', release), nameOf)).toBe(
      'Imbi releases abcdef1',
    )
    expect(
      systemText(
        event(2, 'stage.promotion', {
          ...release,
          reason: 'the project is archived',
          status: 'held',
        }),
        nameOf,
      ),
    ).toBe('The release waits: the project is archived')
  })

  it('names the new owner', () => {
    expect(
      systemText(
        event(1, 'owner.changed', {
          from: 'jenn@example.com',
          to: 'juan@example.com',
        }),
        nameOf,
      ),
    ).toBe('Owner changed to Juan B')
  })

  it('shows the person, the target and the note in the trajectory', async () => {
    const t = task({ status: 'needs_review' }) as unknown as Ticket
    render(
      <div className="flex h-150 flex-col">
        <TrajectoryTab events={LOG} orgSlug="acme" task={t} />
      </div>,
    )
    await screen.findByText('Assigned to Tom K')
    const row = trajectoryRow('Assigned to Tom K')
    expect(row).toHaveAttribute('data-kind', 'system')
    expect(row).not.toHaveTextContent('SYSTEM')
    expect(row).toHaveTextContent('USER')
    expect(row).toHaveTextContent('Jenn F')
    expect(row).toHaveTextContent(NOTE)
  })

  it('keeps a workflow hand-off as the system, with its target', async () => {
    const t = task({ status: 'needs_review' }) as unknown as Ticket
    const events = [
      ...LOG.slice(0, 2),
      event(
        3,
        'handed_off',
        {
          from: { agent_id: 'agt-1', kind: 'agent' },
          to: { assignee: 'tom@example.com', kind: 'person' },
        },
        { actor_id: 'imbi-workflows', actor_kind: 'system' },
      ),
    ]
    render(
      <div className="flex h-150 flex-col">
        <TrajectoryTab events={events} orgSlug="acme" task={t} />
      </div>,
    )
    await screen.findByText('Handed to Tom K')
    const row = trajectoryRow('Handed to Tom K')
    expect(row).toHaveTextContent('SYSTEM')
    expect(row).not.toHaveTextContent('imbi-workflows')
  })

  it('shows the reassignment in the conversation', async () => {
    const t = task({ status: 'needs_review' }) as unknown as Ticket
    render(
      <div className="flex h-150 flex-col">
        <ConversationTab events={LOG} orgSlug="acme" requests={[]} task={t} />
      </div>,
    )
    expect(await screen.findByText('Assigned to Tom K')).toBeInTheDocument()
    expect(screen.getByText('Jenn F')).toBeInTheDocument()
    expect(screen.getByText(NOTE)).toBeInTheDocument()
  })
})
