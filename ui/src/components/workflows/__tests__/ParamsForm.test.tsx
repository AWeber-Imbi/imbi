import { useState } from 'react'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, within } from '@/test/utils'

import { ParamsForm } from '../ParamsForm'
import { type ParamField, paramFields } from '../schemaFields'
import { CONDITION, HTTP, SCRIPT } from './fixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  listOrganizationMembers: vi.fn(),
  listTeams: vi.fn(),
}))

const MEMBER = {
  display_name: 'Ada Lovelace',
  email: 'ada@example.com',
  id: 'u1',
  is_active: true,
  role: 'member',
}

function renderForm(
  fields: ParamField[],
  initial: Record<string, unknown>,
  { outgoingPorts = [] as number[], portsFromBranches = false } = {},
) {
  const onChange = vi.fn()
  const onPortsChange = vi.fn()
  function Harness() {
    const [params, setParams] = useState(initial)
    return (
      <ParamsForm
        fields={fields}
        idPrefix="step"
        onChange={(patch) => {
          setParams((current) => ({ ...current, ...patch }))
          onChange(patch)
        }}
        onPortsChange={(next, mapping) => {
          setParams(next)
          onPortsChange(next, mapping)
        }}
        orgSlug="acme"
        outgoingPorts={outgoingPorts}
        params={params}
        portsFromBranches={portsFromBranches}
        references={[]}
        webhookProject={false}
      />
    )
  }
  render(<Harness />)
  return { onChange, onPortsChange }
}

function renderRecipients(...ids: string[]) {
  return renderForm(
    [{ kind: 'recipients', label: 'To', name: 'to', required: true }],
    { to: ids.map((id) => ({ id, kind: 'user' })) },
  ).onChange
}

describe('ParamsForm recipients', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.listTeams).mockResolvedValue([])
    vi.mocked(endpoints.listOrganizationMembers).mockResolvedValue([
      MEMBER,
      {
        ...MEMBER,
        display_name: 'Gone User',
        email: 'gone@example.com',
        id: 'u2',
        is_active: false,
      },
    ])
  })

  it('offers only active members', async () => {
    renderRecipients('')

    fireEvent.click(await screen.findByText('Choose a user…'))

    expect(
      await screen.findByRole('option', { name: /Ada Lovelace/ }),
    ).toBeVisible()
    expect(screen.queryByRole('option', { name: /Gone User/ })).toBeNull()
  })

  it('picks a member', async () => {
    const onChange = renderRecipients('')

    fireEvent.click(await screen.findByText('Choose a user…'))
    fireEvent.click(
      await screen.findByRole('option', {
        name: /Ada Lovelace <ada@example.com>/,
      }),
    )

    expect(onChange).toHaveBeenCalledWith({ to: [{ id: 'u1', kind: 'user' }] })
  })

  it('shows the id of a user that is not a member', async () => {
    renderRecipients('u9')

    expect(await screen.findByText('u9')).toBeVisible()
  })

  it('switches to a reference', async () => {
    const onChange = renderRecipients('u1')

    fireEvent.click(await screen.findByText('Ada Lovelace <ada@example.com>'))
    fireEvent.click(
      await screen.findByRole('option', { name: /Use a reference/ }),
    )

    expect(onChange).toHaveBeenCalledWith({ to: [{ id: '', kind: 'user' }] })
    expect(screen.getByRole('button', { name: 'Pick a user' })).toBeVisible()
  })

  it('opens a reference in the text input', () => {
    renderRecipients('{{ trigger.user }}')

    expect(screen.getByDisplayValue('{{ trigger.user }}')).toBeVisible()
  })

  it('keeps each row in its own mode when a row above is removed', async () => {
    renderRecipients('{{ trigger.user }}', 'u1')

    fireEvent.click(screen.getByRole('button', { name: 'Remove recipient 1' }))

    expect(
      await screen.findByText('Ada Lovelace <ada@example.com>'),
    ).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Pick a user' })).toBeNull()
  })
})

const CONDITION_FIELDS = paramFields(CONDITION.params_schema, [], 'condition')

const ROW = { a: 'x', b: 'y', operator: 'equals' }

function caseOf(label: null | string) {
  return { conditions: [ROW], label, match: 'all' }
}

function renderCondition(
  params: Record<string, unknown>,
  outgoingPorts: number[] = [],
) {
  return renderForm(CONDITION_FIELDS, params, { outgoingPorts })
}

describe('ParamsForm condition', () => {
  it('shows the boolean fields for a node with no mode', () => {
    renderCondition({ conditions: [ROW] })

    expect(screen.getByRole('radio', { name: 'Boolean' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    expect(
      screen.getByRole('group', { name: 'Conditions' }),
    ).toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Cases' })).toBeNull()
  })

  it('shows the cases in case mode', () => {
    renderCondition({ cases: [caseOf('Prod')], mode: 'case' })

    expect(screen.getByRole('group', { name: 'Cases' })).toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Conditions' })).toBeNull()
  })

  it('edits the match of boolean mode with its conditions', () => {
    const { onChange } = renderCondition({ conditions: [ROW], mode: 'boolean' })
    const group = screen.getByRole('group', { name: 'Conditions' })

    fireEvent.click(within(group).getByRole('radio', { name: 'Any' }))

    expect(onChange).toHaveBeenCalledWith({ conditions: [ROW], match: 'any' })
  })

  it('switches to case mode at once, keeping both ports', () => {
    const { onPortsChange } = renderCondition(
      { conditions: [ROW], match: 'any', mode: 'boolean' },
      [0, 1],
    )

    fireEvent.click(screen.getByRole('radio', { name: 'Case' }))

    expect(onPortsChange).toHaveBeenCalledWith(expect.anything(), [0, 1])
    expect(screen.getByRole('group', { name: 'Cases' })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('switches to boolean mode at once when nothing would be lost', () => {
    const { onPortsChange } = renderCondition(
      { cases: [caseOf(null)], mode: 'case' },
      [0, 1],
    )

    fireEvent.click(screen.getByRole('radio', { name: 'Boolean' }))

    expect(onPortsChange).toHaveBeenCalledWith(expect.anything(), [0, 1])
    expect(
      screen.getByRole('group', { name: 'Conditions' }),
    ).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('asks before a switch removes cases and connections', () => {
    const { onPortsChange } = renderCondition(
      { cases: [caseOf(null), caseOf('B'), caseOf('C')], mode: 'case' },
      [0, 1, 2, 3],
    )

    fireEvent.click(screen.getByRole('radio', { name: 'Boolean' }))

    expect(screen.getByRole('alert')).toHaveTextContent(
      'Switching to Boolean removes 2 cases and 2 connections.',
    )
    expect(onPortsChange).not.toHaveBeenCalled()
  })

  it('asks before a switch removes the label of the first case', () => {
    renderCondition({ cases: [caseOf('Prod')], mode: 'case' })

    fireEvent.click(screen.getByRole('radio', { name: 'Boolean' }))

    expect(screen.getByRole('alert')).toHaveTextContent(
      'Switching to Boolean removes the label Prod.',
    )
  })

  it('switches when the removal is confirmed', () => {
    const { onPortsChange } = renderCondition(
      { cases: [caseOf('A'), caseOf('B')], mode: 'case' },
      [1],
    )

    fireEvent.click(screen.getByRole('radio', { name: 'Boolean' }))
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Switching to Boolean removes the label A, 1 case and 1 connection.',
    )
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))

    expect(onPortsChange).toHaveBeenCalledWith(expect.anything(), [0, null, 1])
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('keeps the mode when the removal is cancelled', () => {
    const { onChange, onPortsChange } = renderCondition(
      { cases: [caseOf('A'), caseOf('B')], mode: 'case' },
      [1],
    )

    fireEvent.click(screen.getByRole('radio', { name: 'Boolean' }))
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    expect(screen.queryByRole('alert')).toBeNull()
    expect(onPortsChange).not.toHaveBeenCalled()
    expect(onChange).not.toHaveBeenCalled()
  })

  it('drops the question once the params it was about change', () => {
    renderCondition({ cases: [caseOf('Prod')], mode: 'case' })
    fireEvent.click(screen.getByRole('radio', { name: 'Boolean' }))
    const label = screen.getByLabelText('Case 1 label')

    fireEvent.change(label, { target: { value: '' } })
    fireEvent.change(label, { target: { value: 'Staging' } })

    expect(screen.queryByRole('alert')).toBeNull()
  })
})

describe('ParamsForm list', () => {
  it('removes a branch and the port of its edges', () => {
    const { onPortsChange } = renderForm(
      paramFields(SCRIPT.params_schema),
      { branches: ['low', 'mid', 'high'] },
      { portsFromBranches: true },
    )

    fireEvent.click(screen.getByRole('button', { name: 'Remove item 2' }))

    expect(onPortsChange).toHaveBeenCalledWith({ branches: ['low', 'high'] }, [
      0,
      null,
      1,
    ])
  })

  it('removes a branch of a type with fixed ports as a plain item', () => {
    const { onChange, onPortsChange } = renderForm(
      paramFields(SCRIPT.params_schema),
      { branches: ['low', 'mid'] },
    )

    fireEvent.click(screen.getByRole('button', { name: 'Remove item 1' }))

    expect(onChange).toHaveBeenCalledWith({ branches: ['mid'] })
    expect(onPortsChange).not.toHaveBeenCalled()
  })

  it('removes an item of a list that is not branches', () => {
    const { onChange, onPortsChange } = renderForm(
      [{ kind: 'list', label: 'Labels', name: 'labels', required: false }],
      { labels: ['a', 'b'] },
      { portsFromBranches: true },
    )

    fireEvent.click(screen.getByRole('button', { name: 'Remove item 1' }))

    expect(onChange).toHaveBeenCalledWith({ labels: ['b'] })
    expect(onPortsChange).not.toHaveBeenCalled()
  })
})

describe('ParamsForm shownWhen', () => {
  const fields: ParamField[] = [
    {
      default: 'project_ids',
      kind: 'select',
      label: 'Target',
      name: 'target',
      options: [
        { label: 'Project ids', value: 'project_ids' },
        { label: 'Repository url', value: 'repository_url' },
      ],
      required: false,
    },
    {
      kind: 'text',
      label: 'Repository url',
      name: 'repository_url',
      required: false,
      shownWhen: { target: 'repository_url' },
    },
  ]

  it('hides a field of another target, by the default', () => {
    renderForm(fields, {})
    expect(
      screen.queryByText('Repository url', { selector: 'label' }),
    ).toBeNull()
    expect(screen.getByText('Project ids')).toBeVisible()
  })

  it('shows the field of the chosen target', () => {
    renderForm(fields, { target: 'repository_url' })
    expect(
      screen.getByText('Repository url', { selector: 'label' }),
    ).toBeVisible()
  })

  function chooseTarget(label: string) {
    fireEvent.click(screen.getByRole('combobox', { name: /^Target/ }))
    fireEvent.click(screen.getByRole('option', { name: label }))
  }

  it('removes the value of a field that a target change hides', () => {
    const { onChange } = renderForm(fields, {
      repository_url: '',
      target: 'repository_url',
    })
    chooseTarget('Project ids')
    expect(onChange.mock.calls[0][0]).toStrictEqual({
      repository_url: undefined,
      target: 'project_ids',
    })
  })

  it('keeps the value of the field of the chosen target', () => {
    const { onChange } = renderForm(fields, {})
    chooseTarget('Repository url')
    expect(onChange.mock.calls[0][0]).toStrictEqual({
      target: 'repository_url',
    })
  })
})

describe('ParamsForm HTTP request', () => {
  const fields = paramFields(HTTP.params_schema, HTTP.raw_params, 'http')
  const only = (...names: string[]) =>
    fields.filter((field) => names.includes(field.name))
  const GITHUB = {
    header: 'Authorization',
    prefix: 'Bearer ',
    purpose: 'github_read',
    reference: 'secret://team/github_token',
  }

  function chooseAuth(label: string) {
    fireEvent.click(screen.getByRole('combobox', { name: /^Auth/ }))
    fireEvent.click(screen.getByRole('option', { name: label }))
  }

  it('adds a secret once it has a name', () => {
    const { onChange } = renderForm(only('secrets'), {})
    fireEvent.click(screen.getByRole('button', { name: 'Add secret' }))
    expect(onChange).toHaveBeenLastCalledWith({ secrets: {} })
    fireEvent.change(screen.getByLabelText('Secret 1 name'), {
      target: { value: 'github' },
    })
    fireEvent.change(screen.getByLabelText('Secret 1 reference'), {
      target: { value: GITHUB.reference },
    })
    fireEvent.change(screen.getByLabelText('Secret 1 purpose'), {
      target: { value: GITHUB.purpose },
    })
    expect(onChange).toHaveBeenLastCalledWith({ secrets: { github: GITHUB } })
  })

  it('edits the header and prefix of a secret', () => {
    const { onChange } = renderForm(only('secrets'), {
      secrets: { github: GITHUB },
    })
    fireEvent.change(screen.getByLabelText('Secret 1 header'), {
      target: { value: 'X-Api-Key' },
    })
    fireEvent.change(screen.getByLabelText('Secret 1 prefix'), {
      target: { value: '' },
    })
    expect(onChange).toHaveBeenLastCalledWith({
      secrets: { github: { ...GITHUB, header: 'X-Api-Key', prefix: '' } },
    })
  })

  it('flags a bad name, reference, or purpose', () => {
    renderForm(only('secrets'), { secrets: { github: GITHUB } })
    fireEvent.change(screen.getByLabelText('Secret 1 name'), {
      target: { value: 'GitHub' },
    })
    fireEvent.change(screen.getByLabelText('Secret 1 reference'), {
      target: { value: 'team/github_token' },
    })
    fireEvent.change(screen.getByLabelText('Secret 1 purpose'), {
      target: { value: 'Read' },
    })
    expect(screen.getByLabelText('Secret 1 name')).toHaveAttribute(
      'aria-invalid',
      'true',
    )
    expect(
      screen.getByText(/use a secret reference, such as/),
    ).toBeInTheDocument()
    expect(screen.getByText(/^Purpose: use lowercase/)).toBeInTheDocument()
  })

  it('picks the auth secret from the secrets, or none', () => {
    const { onChange } = renderForm(only('secrets', 'auth'), {
      secrets: { github: GITHUB },
    })
    chooseAuth('github')
    expect(onChange).toHaveBeenLastCalledWith({ auth: 'github' })
    chooseAuth('None')
    expect(onChange).toHaveBeenLastCalledWith({ auth: undefined })
  })

  it('follows a rename of the auth secret and clears it on removal', () => {
    const { onChange } = renderForm(only('secrets', 'auth'), {
      auth: 'github',
      secrets: { github: GITHUB },
    })
    fireEvent.change(screen.getByLabelText('Secret 1 name'), {
      target: { value: 'gh' },
    })
    expect(onChange).toHaveBeenLastCalledWith({
      auth: 'gh',
      secrets: { gh: GITHUB },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Remove secret 1' }))
    expect(onChange).toHaveBeenLastCalledWith({
      auth: undefined,
      secrets: {},
    })
  })

  it('keeps the auth secret across a repeated name', () => {
    const OTHER = { ...GITHUB, reference: 'secret://team/other' }
    const { onChange } = renderForm(only('secrets', 'auth'), {
      auth: 'b',
      secrets: { a: OTHER, b: GITHUB },
    })
    fireEvent.change(screen.getByLabelText('Secret 1 name'), {
      target: { value: 'b' },
    })
    fireEvent.change(screen.getByLabelText('Secret 2 name'), {
      target: { value: 'c' },
    })
    expect(onChange).toHaveBeenLastCalledWith({
      auth: 'c',
      secrets: { b: OTHER, c: GITHUB },
    })
  })

  it('takes any header name', () => {
    const { onChange } = renderForm(only('headers'), {})
    fireEvent.click(screen.getByRole('button', { name: 'Add input' }))
    fireEvent.change(screen.getByLabelText('Input 1 name'), {
      target: { value: 'X-GitHub-Api-Version' },
    })
    expect(screen.queryByText(/Use lowercase letters/)).toBeNull()
    expect(onChange).toHaveBeenLastCalledWith({
      headers: { 'X-GitHub-Api-Version': '' },
    })
  })
})

describe('ParamsForm select', () => {
  const status: ParamField = {
    kind: 'select',
    label: 'Status',
    name: 'status',
    options: [
      { label: 'Success', value: 'success' },
      { label: 'Failure', value: 'failure' },
    ],
    required: false,
  }

  function openStatus() {
    fireEvent.click(screen.getByRole('combobox', { name: /^Status/ }))
  }

  it('clears an optional value with None', () => {
    const { onChange } = renderForm([status], { status: 'success' })
    openStatus()
    fireEvent.click(screen.getByRole('option', { name: 'None' }))
    expect(onChange).toHaveBeenCalledWith({ status: undefined })
    expect(screen.getByText('Choose…')).toBeVisible()
  })

  it('keeps a real option named like the None sentinel', () => {
    const { onChange } = renderForm(
      [{ ...status, options: [{ label: 'Literal', value: '__none__' }] }],
      {},
    )
    openStatus()
    fireEvent.click(screen.getByRole('option', { name: 'Literal' }))
    expect(onChange).toHaveBeenCalledWith({ status: '__none__' })
  })

  it('offers no None for a required value', () => {
    renderForm([{ ...status, required: true }], {})
    openStatus()
    expect(screen.queryByRole('option', { name: 'None' })).toBeNull()
  })

  it('offers no None for a value with a default', () => {
    renderForm([{ ...status, default: 'success' }], {})
    openStatus()
    expect(screen.queryByRole('option', { name: 'None' })).toBeNull()
  })
})
