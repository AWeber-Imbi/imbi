import { arraySwap } from '@dnd-kit/sortable'
import userEvent from '@testing-library/user-event'
import { toast } from 'sonner'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import {
  decideTicketStage,
  getInitiative,
  listInitiativeMergeChecks,
  listInitiatives,
  overrideTicketStage,
  patchInitiative,
} from '@/api/endpoints'
import { act, fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { Initiative, InitiativeStage, Ticket } from '@/types'

import { GateActions } from '../GateActions'
import { emptyRoles } from '../initiativeData'
import { InitiativeProcess } from '../InitiativeProcess'
import { StageLine } from '../StageLine'
import { blankStage, holderOf, removeStage, stageErrors } from '../stageTable'

vi.mock('sonner', () => ({ toast: { error: vi.fn() } }))

const held = vi.hoisted(() => ({
  email: '',
  permissions: new Set<string>(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  decideTicketStage: vi.fn(),
  getInitiative: vi.fn(),
  listAgents: vi.fn(async () => []),
  listEnvironments: vi.fn(async () => []),
  listInitiativeMergeChecks: vi.fn(async () => []),
  listInitiatives: vi.fn(),
  listTeams: vi.fn(async () => []),
  overrideTicketStage: vi.fn(),
  patchInitiative: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) => held.permissions.has(name),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { email: held.email } }),
}))

const stage = (over: Partial<InitiativeStage>) => ({ ...blankStage(), ...over })

const TABLE = [
  stage({ holder: holderOf('agent:triage'), stage: 'triage' }),
  stage({
    approver: { agent: null, role: 'product-owner' },
    exit: 'decision',
    on_no: 'triage',
    stage: 'decide',
  }),
  stage({ holder: holderOf('agent:coder'), stage: 'build' }),
]

const leads = {
  guidance: 'Be brief.',
  id: 'i1',
  key: 'LEADS',
  name: 'Sales leads',
  roles: { 'product-owner': 'ada@example.com' },
  stages: TABLE,
  status: 'active',
} as unknown as Initiative

beforeEach(() => {
  vi.clearAllMocks()
  held.permissions = new Set(['initiative:process', 'initiative:read'])
  vi.mocked(getInitiative).mockResolvedValue(leads)
  vi.mocked(listInitiatives).mockResolvedValue([leads])
})

describe('the stage table', () => {
  it('finds the problems that the server finds', () => {
    expect(stageErrors(TABLE)).toEqual([undefined, undefined, undefined])
    const [triage, decide] = TABLE
    expect(stageErrors([stage({ stage: 'a' })])[0]).toMatch('Choose who')
    expect(stageErrors([triage, triage])[1]).toMatch('Two stages')
    expect(stageErrors(arraySwap([triage, decide], 0, 1))[0]).toMatch(
      'not before',
    )
    const own = { ...decide, approver: { agent: 'triage', role: null } }
    expect(stageErrors([triage, own])[1]).toMatch('cannot approve')
  })

  it('lets a stage that waits for a release promote', () => {
    const merged = stage({ exit: 'fact', fact: 'merged', stage: 'merged' })
    const released = stage({
      exit: 'fact',
      fact: 'released',
      promote: true,
      review_agent: 'reviewer',
      stage: 'released',
    })
    expect(stageErrors([merged, released])).toEqual([undefined, undefined])
    const deployed = {
      ...released,
      environment: 'production',
      fact: 'deployed' as const,
    }
    expect(stageErrors([merged, deployed])[1]).toMatch('wait for a deploy')
  })

  it('closes a ticket after a no when its stage is gone', () => {
    expect(removeStage(TABLE, 0)[0].on_no).toBeNull()
  })

  it('names each role that nobody has', () => {
    expect(emptyRoles(leads)).toEqual([])
    expect(emptyRoles({ roles: {}, stages: TABLE })).toEqual(['product-owner'])
    const work = [stage({ holder: { roles: ['dev', 'lead'] }, stage: 'a' })]
    // One of the roles is sufficient.
    expect(emptyRoles({ roles: { lead: 'x' }, stages: work })).toEqual([])
  })
})

describe('InitiativeProcess', () => {
  it('saves only its change, over the process that it read', async () => {
    vi.mocked(patchInitiative).mockResolvedValue(leads)
    render(<InitiativeProcess initiative={leads} orgSlug="acme" />)
    const save = screen.getByRole('button', { name: 'Save process' })
    expect(save).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Add stage' }))
    expect(save).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Name of stage 4'), {
      target: { value: 'check' },
    })
    fireEvent.change(screen.getByLabelText('Roles that do check'), {
      target: { value: 'QA, lead dev' },
    })
    fireEvent.click(save)
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'LEADS', [
        { op: 'test', path: '/guidance', value: 'Be brief.' },
        { op: 'test', path: '/stages', value: TABLE },
        { op: 'test', path: '/record_only', value: false },
        {
          op: 'replace',
          path: '/stages',
          value: [
            ...TABLE,
            stage({
              holder: {
                agent: null,
                owner_team: false,
                roles: ['qa', 'lead-dev'],
                team: null,
              },
              stage: 'check',
            }),
          ],
        },
      ]),
    )
  })

  it('keeps who decides after a click on the same kind of stage', () => {
    render(<InitiativeProcess initiative={leads} orgSlug="acme" />)
    const role = screen.getByLabelText('Role that decides decide')
    const decide = screen.getByRole('radiogroup', { name: /decide/ })
    fireEvent.click(within(decide).getByRole('radio', { name: 'Decision' }))
    expect(role).toHaveValue('product-owner')
  })

  it('waits for a deployment to an environment', async () => {
    vi.mocked(patchInitiative).mockResolvedValue(leads)
    render(<InitiativeProcess initiative={leads} orgSlug="acme" />)
    const build = screen.getByRole('radiogroup', { name: /build/ })
    fireEvent.click(within(build).getByRole('radio', { name: 'Fact' }))
    fireEvent.click(screen.getByLabelText(/Only record/))
    fireEvent.click(screen.getByRole('button', { name: 'Save process' }))
    await waitFor(() => expect(patchInitiative).toHaveBeenCalled())
    const operations = vi.mocked(patchInitiative).mock.calls[0][2]
    expect(operations).toContainEqual({
      op: 'replace',
      path: '/record_only',
      value: true,
    })
    expect(JSON.stringify(operations)).toContain('merged')
    expect(
      stageErrors([
        { ...blankStage(), exit: 'fact', fact: 'deployed', stage: 'live' },
      ]),
    ).toEqual(['Choose an environment.'])
  })

  it('chooses what a failed check does after a promotion', async () => {
    vi.mocked(patchInitiative).mockResolvedValue(leads)
    const deploys = [
      stage({
        environment: 'staging',
        exit: 'fact',
        fact: 'deployed',
        stage: 'staging',
      }),
      stage({
        environment: 'production',
        exit: 'fact',
        fact: 'deployed',
        promote: true,
        stage: 'production',
      }),
    ]
    render(
      <InitiativeProcess
        initiative={{ ...leads, stages: deploys } as Initiative}
        orgSlug="acme"
      />,
    )
    const select = screen.getByRole('combobox', { name: 'When a check fails' })
    expect(select).toHaveTextContent('Hold the next promotion')
    await userEvent.click(select)
    await userEvent.click(
      screen.getByRole('option', { name: 'Roll back the deploy' }),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Save process' }))
    await waitFor(() => expect(patchInitiative).toHaveBeenCalled())
    expect(vi.mocked(patchInitiative).mock.calls[0][2]).toContainEqual({
      op: 'replace',
      path: '/stages',
      value: [deploys[0], { ...deploys[1], on_failed_check: 'rollback' }],
    })
  })

  it('shows the stage of the link', () => {
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    render(
      <InitiativeProcess initiative={leads} linked="build" orgSlug="acme" />,
    )
    expect(scroll.mock.contexts).toEqual([
      screen.getByRole('group', { name: 'Build' }),
    ])
    expect(screen.getByRole('link', { name: 'Link to build' })).toHaveAttribute(
      'href',
      '/initiatives/LEADS/process/build',
    )
  })

  it('warns about the tickets of a stage that gets a new name', () => {
    render(<InitiativeProcess initiative={leads} orgSlug="acme" />)
    fireEvent.change(screen.getByLabelText('Name of stage 1'), {
      target: { value: 'sort' },
    })
    expect(screen.getByText(/Tickets in Triage go to/)).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent(
      'triage is not before this stage',
    )
  })

  it('keeps the draft when a different person changed the process', async () => {
    vi.mocked(patchInitiative).mockRejectedValue(
      new ApiError(422, 'x', { detail: 'Patch test operation failed: [..]' }),
    )
    render(<InitiativeProcess initiative={leads} orgSlug="acme" />)
    fireEvent.change(screen.getByLabelText('Guidance'), {
      target: { value: 'Be kind.' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save process' }))
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        expect.stringMatching('A different person changed'),
      ),
    )
    expect(screen.getByLabelText('Guidance')).toHaveValue('Be kind.')
  })

  it('names each repository where GitHub can merge first', async () => {
    vi.mocked(listInitiativeMergeChecks).mockResolvedValue([
      { name: 'Web', problem: 'not_required', project_id: 'p1', slug: 'web' },
      { name: 'Api', problem: null, project_id: 'p2', slug: 'api' },
    ])
    render(<InitiativeProcess initiative={leads} orgSlug="acme" />)
    expect(await screen.findByRole('link', { name: 'Web' })).toHaveAttribute(
      'href',
      '/projects/web/p1',
    )
    expect(screen.queryByRole('link', { name: 'Api' })).toBeNull()
  })

  it('cannot change without initiative:process', () => {
    held.permissions = new Set(['initiative:read'])
    render(<InitiativeProcess initiative={leads} orgSlug="acme" />)
    expect(screen.getByLabelText('Guidance')).toBeDisabled()
    expect(screen.queryByRole('button', { name: 'Save process' })).toBeNull()
  })
})

describe('GateActions', () => {
  const show = (email: string, at = 'decide') => {
    held.email = email
    render(
      <GateActions
        assignee={null}
        initiative="LEADS"
        orgSlug="acme"
        shortId="T-1"
        stage={at}
      >
        other actions
      </GateActions>,
    )
  }

  it('sends the answer of the approver, with where it goes', async () => {
    vi.mocked(decideTicketStage).mockResolvedValue({} as Ticket)
    show('Ada@example.com')
    fireEvent.click(await screen.findByRole('button', { name: 'No' }))
    fireEvent.change(screen.getByLabelText('Note'), {
      target: { value: 'Too small' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Back to Triage' }))
    await waitFor(() =>
      expect(decideTicketStage).toHaveBeenCalledWith('acme', 'T-1', {
        decision: 'no',
        note: 'Too small',
        stage: 'decide',
      }),
    )
  })

  it('gives an administrator an override that needs a reason', async () => {
    held.permissions.add('initiative:override')
    vi.mocked(overrideTicketStage).mockResolvedValue({} as Ticket)
    show('bob@example.com')
    fireEvent.click(await screen.findByRole('button', { name: 'Override' }))
    const send = screen.getByRole('button', { name: 'Go to Build' })
    expect(send).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Reason'), {
      target: { value: 'Bob is away' },
    })
    fireEvent.click(send)
    await waitFor(() =>
      expect(overrideTicketStage).toHaveBeenCalledWith('acme', 'T-1', {
        reason: 'Bob is away',
        stage: 'decide',
      }),
    )
  })

  it('closes after a yes at a gate that a fact skipped', async () => {
    held.email = 'ada@example.com'
    render(
      <GateActions
        initiative="LEADS"
        orgSlug="acme"
        shortId="T-1"
        skipped={['decide']}
        stage="decide"
      />,
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Yes' }))
    expect(
      screen.getByRole('button', { name: 'Close it as done' }),
    ).toBeInTheDocument()
  })

  it('goes to a skipped gate after a yes at the last stage', async () => {
    vi.mocked(getInitiative).mockResolvedValue({
      ...leads,
      stages: TABLE.slice(0, 2),
    })
    held.email = 'ada@example.com'
    render(
      <GateActions
        initiative="LEADS"
        orgSlug="acme"
        shortId="T-1"
        skipped={['triage']}
        stage="decide"
      />,
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Yes' }))
    expect(
      screen.getByRole('button', { name: 'Go to Triage' }),
    ).toBeInTheDocument()
  })

  it('gives other people nothing at a gate', async () => {
    show('bob@example.com')
    await waitFor(() => expect(getInitiative).toHaveBeenCalled())
    // Let the stage reach the component: it shows nothing before that too.
    await act(async () => {
      await vi.mocked(getInitiative).mock.results[0].value
    })
    expect(screen.queryByText('other actions')).toBeNull()
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('shows no actions and offers a retry when the process fails', async () => {
    vi.mocked(getInitiative).mockRejectedValue(new Error('down'))
    held.email = 'ada@example.com'
    render(
      <>
        <StageLine
          orgSlug="acme"
          task={
            {
              assignee: null,
              custom_fields: { stage: 'build' },
              initiative: { key: 'LEADS' },
              status: 'queued',
            } as unknown as Ticket
          }
        />
        <GateActions
          initiative="LEADS"
          orgSlug="acme"
          shortId="T-1"
          stage="build"
        >
          other actions
        </GateActions>
      </>,
    )
    const retry = await screen.findByRole(
      'button',
      { name: 'Try again' },
      { timeout: 5000 },
    )
    expect(screen.queryByText('other actions')).toBeNull()
    vi.mocked(getInitiative).mockResolvedValue(leads)
    fireEvent.click(retry)
    expect(await screen.findByText('other actions')).toBeInTheDocument()
  })

  it('keeps the other actions in a stage that is no gate', async () => {
    show('ada@example.com', 'build')
    // Not before the stage is known: the server can refuse them.
    expect(screen.queryByText('other actions')).toBeNull()
    expect(await screen.findByText('other actions')).toBeInTheDocument()
  })
})
