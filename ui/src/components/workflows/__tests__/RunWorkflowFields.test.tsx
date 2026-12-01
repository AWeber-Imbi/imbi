import { useState } from 'react'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { ParamsForm } from '../ParamsForm'
import type { ReferenceGroup } from '../references'
import { paramFields } from '../schemaFields'
import type { WorkflowSummary } from '../types'
import { node, RUN_WORKFLOW, workflow } from './fixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getWorkflowVersion: vi.fn(),
  listWorkflows: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      is_admin: true,
      organizations: [{ organization_slug: 'acme', permissions: [] }],
      permissions: [],
    },
  }),
}))

type Inputs = { name: string; type: string }[]

function summary(overrides: Partial<WorkflowSummary>): WorkflowSummary {
  const { version: _version, ...rest } = workflow({
    active_version: 1,
    status: 'active',
  })
  return { ...rest, ...overrides }
}

function version(triggers: Record<string, Inputs>) {
  const { version: base } = workflow()
  return {
    ...base,
    graph: {
      edges: [],
      nodes: Object.entries(triggers).map(([id, inputs]) =>
        node({ id, params: { inputs }, type: 'manual' }),
      ),
    },
  }
}

const VERSIONS = {
  branching: version({
    first: [{ name: 'alpha', type: 'string' }],
    second: [{ name: 'beta', type: 'string' }],
  }),
  quiet: version({ 'quiet-start': [] }),
  remediate: version({
    'remediate-start': [
      { name: 'severity', type: 'string' },
      { name: 'count', type: 'number' },
    ],
  }),
  rollback: version({
    'rollback-start': [{ name: 'severity', type: 'string' }],
  }),
}

const WORKFLOWS = [
  summary({ name: 'Triage', slug: 'triage' }),
  summary({ name: 'Remediate', slug: 'remediate' }),
  summary({ name: 'Rollback', slug: 'rollback' }),
  summary({ name: 'Quiet', slug: 'quiet' }),
  summary({ name: 'Paused', slug: 'paused', status: 'paused' }),
  summary({
    active_trigger_types: ['schedule'],
    name: 'Nightly',
    slug: 'nightly',
  }),
]

const REFERENCES: ReferenceGroup[] = [
  {
    key: 'triage',
    mayNotRun: false,
    references: [{ path: 'triage.result.total', type: 'number' }],
    title: 'Triage step',
  },
]

async function inputRows() {
  return within(await screen.findByRole('group', { name: 'Inputs' }))
}

function renderStep(
  initial: Record<string, unknown>,
  references: ReferenceGroup[] = [],
) {
  const onChange = vi.fn()
  function Harness() {
    const [params, setParams] = useState(initial)
    return (
      <ParamsForm
        fields={paramFields(RUN_WORKFLOW.params_schema)}
        idPrefix="step"
        onChange={(patch) => {
          setParams((current) => ({ ...current, ...patch }))
          onChange(patch)
        }}
        onRemoveItem={vi.fn()}
        orgSlug="acme"
        params={params}
        references={references}
        webhookProject={false}
        workflowSlug="triage"
      />
    )
  }
  render(<Harness />)
  return onChange
}

function rowNames(rows: Awaited<ReturnType<typeof inputRows>>) {
  return rows
    .getAllByRole('textbox')
    .map((box) => (box as HTMLInputElement).labels?.[0]?.textContent)
}

describe('the Run workflow step form', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.listWorkflows).mockResolvedValue(WORKFLOWS)
    vi.mocked(endpoints.getWorkflowVersion).mockImplementation(
      async (_org, slug) => VERSIONS[slug as keyof typeof VERSIONS],
    )
  })

  it('offers only other active workflows with a manual trigger', async () => {
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      ...WORKFLOWS,
      summary({ active_version: null, name: 'Unreleased', slug: 'new' }),
    ])
    renderStep({})

    fireEvent.click(await screen.findByText('Choose…'))

    expect(
      (await screen.findAllByRole('option')).map(
        (option) => option.textContent,
      ),
    ).toEqual(['Remediate', 'Rollback', 'Quiet'])
  })

  it('keeps a saved target that is no longer active in the picker', async () => {
    renderStep({ workflow: 'paused' })

    await screen.findByText('Workflow paused is not active.')

    expect(
      screen.getByRole('combobox', { name: /^Workflow/ }),
    ).toHaveTextContent('paused')
  })

  it('asks for a target before it shows inputs', async () => {
    renderStep({})

    expect(
      await screen.findByText('Choose a workflow to fill in its inputs.'),
    ).toBeVisible()
  })

  it('shows one row with the saved value for each input of the target', async () => {
    renderStep({
      inputs: { count: 3, severity: 'high' },
      workflow: 'remediate',
    })
    const rows = await inputRows()

    expect(rowNames(rows)).toEqual(['severity', 'count'])
    expect(rows.getByRole('textbox', { name: 'severity' })).toHaveValue('high')
    expect(rows.getByRole('textbox', { name: 'count' })).toHaveValue('3')
    expect(rows.getByText('number')).toBeVisible()
  })

  it('stores what is typed in a row', async () => {
    const onChange = renderStep({
      inputs: { severity: 'high' },
      workflow: 'remediate',
    })
    const rows = await inputRows()

    fireEvent.change(rows.getByRole('textbox', { name: 'count' }), {
      target: { value: '{{ triage.result.total }}' },
    })

    expect(onChange).toHaveBeenLastCalledWith({
      inputs: { count: '{{ triage.result.total }}', severity: 'high' },
    })
  })

  it('removes a cleared number input', async () => {
    const onChange = renderStep({
      inputs: { count: '3', severity: 'high' },
      workflow: 'remediate',
    })
    const rows = await inputRows()

    fireEvent.change(rows.getByRole('textbox', { name: 'count' }), {
      target: { value: '' },
    })

    expect(onChange).toHaveBeenLastCalledWith({
      inputs: { severity: 'high' },
    })
  })

  it('keeps a cleared string input as an empty string', async () => {
    const onChange = renderStep({
      inputs: { count: '3', severity: 'high' },
      workflow: 'remediate',
    })
    const rows = await inputRows()

    fireEvent.change(rows.getByRole('textbox', { name: 'severity' }), {
      target: { value: '' },
    })

    expect(onChange).toHaveBeenLastCalledWith({
      inputs: { count: '3', severity: '' },
    })
  })

  it('offers the references of earlier steps in each row', async () => {
    renderStep({ workflow: 'rollback' }, REFERENCES)
    const rows = await inputRows()

    fireEvent.click(rows.getByRole('button', { name: 'Insert a reference' }))

    expect(await screen.findByText('Triage step')).toBeVisible()
    expect(screen.getByText('triage.result.total')).toBeVisible()
  })

  it('says when the target takes no inputs', async () => {
    renderStep({ workflow: 'quiet' })

    expect(
      await screen.findByText('This workflow takes no inputs.'),
    ).toBeVisible()
  })

  it('says when the target is not active', async () => {
    renderStep({ workflow: 'paused' })

    expect(
      await screen.findByText('Workflow paused is not active.'),
    ).toBeVisible()
  })

  it('says when the target is not found', async () => {
    renderStep({ workflow: 'gone' })

    expect(
      await screen.findByText('Workflow gone was not found.'),
    ).toBeVisible()
  })

  it('says when the inputs of the target cannot be loaded', async () => {
    vi.mocked(endpoints.getWorkflowVersion).mockRejectedValue(new Error('boom'))
    renderStep({ workflow: 'remediate' })

    expect(
      await screen.findByText('Could not load the inputs of this workflow.'),
    ).toBeVisible()
  })

  it('shows the inputs of the manual trigger that the step names', async () => {
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      ...WORKFLOWS,
      summary({ name: 'Branching', slug: 'branching' }),
    ])
    renderStep({ trigger: 'second', workflow: 'branching' })
    const rows = await inputRows()

    expect(rowNames(rows)).toEqual(['beta'])
  })

  it('says when the target has no manual trigger of that id', async () => {
    renderStep({ trigger: 'missing', workflow: 'remediate' })

    expect(
      await screen.findByText(
        'Workflow remediate has no manual trigger missing.',
      ),
    ).toBeVisible()
  })

  it('asks for a trigger when the target has more than one', async () => {
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      ...WORKFLOWS,
      summary({ name: 'Branching', slug: 'branching' }),
    ])
    renderStep({ workflow: 'branching' })

    expect(
      await screen.findByText(
        'Workflow branching has more than one manual trigger. Set Trigger to the one to run.',
      ),
    ).toBeVisible()
  })

  it('drops the values that a new trigger does not declare', async () => {
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      ...WORKFLOWS,
      summary({ name: 'Branching', slug: 'branching' }),
    ])
    const onChange = renderStep({
      inputs: { alpha: '1' },
      trigger: 'first',
      workflow: 'branching',
    })
    await screen.findByRole('textbox', { name: 'alpha' })

    fireEvent.change(screen.getByRole('textbox', { name: 'Trigger' }), {
      target: { value: 'second' },
    })

    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith({ inputs: {} }),
    )
  })

  it('stores a cleared trigger as null', async () => {
    vi.mocked(endpoints.listWorkflows).mockResolvedValue([
      ...WORKFLOWS,
      summary({ name: 'Branching', slug: 'branching' }),
    ])
    const onChange = renderStep({ trigger: 'first', workflow: 'branching' })
    await screen.findByRole('textbox', { name: 'alpha' })

    fireEvent.change(screen.getByRole('textbox', { name: 'Trigger' }), {
      target: { value: '' },
    })

    expect(onChange).toHaveBeenCalledWith({ trigger: null })
  })

  it('clears the trigger when the target changes', async () => {
    const onChange = renderStep({
      trigger: 'remediate-start',
      workflow: 'remediate',
    })
    await screen.findByRole('textbox', { name: 'count' })

    fireEvent.click(screen.getByText('Remediate'))
    fireEvent.click(await screen.findByRole('option', { name: 'Rollback' }))

    expect(onChange).toHaveBeenCalledWith({
      trigger: null,
      workflow: 'rollback',
    })
  })

  it('drops the values that a new target does not declare', async () => {
    const onChange = renderStep({
      inputs: { count: '3', severity: 'high' },
      workflow: 'remediate',
    })
    await screen.findByRole('textbox', { name: 'count' })

    fireEvent.click(screen.getByText('Remediate'))
    fireEvent.click(await screen.findByRole('option', { name: 'Rollback' }))

    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith({
        inputs: { severity: 'high' },
      }),
    )
  })

  it('keeps the values of a saved step whose target dropped an input', async () => {
    const onChange = renderStep({
      inputs: { count: '3', severity: 'high' },
      workflow: 'rollback',
    })

    await screen.findByRole('textbox', { name: 'severity' })

    expect(onChange).not.toHaveBeenCalled()
  })
})
