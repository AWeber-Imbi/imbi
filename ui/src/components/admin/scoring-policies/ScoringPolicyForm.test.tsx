import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { ScoringPolicyForm } from './ScoringPolicyForm'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  listBlueprints: vi.fn().mockResolvedValue([
    {
      edge: 'DEPLOYED_IN',
      json_schema: JSON.stringify({
        properties: { url: { title: 'URL', type: 'string' } },
      }),
      kind: 'relationship',
      name: 'Environment URLs',
      source: 'Project',
      target: 'Environment',
    },
  ]),
  listEnvironments: vi
    .fn()
    .mockResolvedValue([{ name: 'Production', slug: 'production' }]),
  listLinkDefinitions: vi.fn().mockResolvedValue([]),
  listProjectTypes: vi.fn().mockResolvedValue([]),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

describe('ScoringPolicyForm deployment_status', () => {
  it('saves a deployment status policy with its environment and scores', async () => {
    const onSave = vi.fn()
    render(
      <ScoringPolicyForm onCancel={vi.fn()} onSave={onSave} policy={null} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Deployment Status' }))
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: 'Prod deploys' },
    })
    fireEvent.click(screen.getByRole('combobox', { name: /Environment/ }))
    fireEvent.click(await screen.findByRole('option', { name: 'Production' }))
    fireEvent.change(screen.getByLabelText('Rolled back'), {
      target: { value: '10' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Create Policy' }))

    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(
        expect.objectContaining({
          category: 'deployment_status',
          environment_slug: 'production',
          slug: 'prod-deploys',
          status_score_map: {
            failed: 0,
            in_progress: 100,
            missing: 100,
            pending: 100,
            rolled_back: 10,
            success: 100,
          },
        }),
      ),
    )
  })

  it('requires an environment', () => {
    const onSave = vi.fn()
    render(
      <ScoringPolicyForm onCancel={vi.fn()} onSave={onSave} policy={null} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Deployment Status' }))
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: 'Prod deploys' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Create Policy' }))
    expect(screen.getByText('Environment is required')).toBeInTheDocument()
    expect(onSave).not.toHaveBeenCalled()
  })

  it('saves a score in exponent form as its value', async () => {
    const onSave = vi.fn()
    render(
      <ScoringPolicyForm onCancel={vi.fn()} onSave={onSave} policy={null} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Deployment Status' }))
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: 'Prod deploys' },
    })
    fireEvent.click(screen.getByRole('combobox', { name: /Environment/ }))
    fireEvent.click(await screen.findByRole('option', { name: 'Production' }))
    fireEvent.change(screen.getByLabelText('Rolled back'), {
      target: { value: '1e2' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Create Policy' }))

    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(
        expect.objectContaining({
          status_score_map: expect.objectContaining({ rolled_back: 100 }),
        }),
      ),
    )
  })

  it('requires at least one score', async () => {
    const onSave = vi.fn()
    render(
      <ScoringPolicyForm onCancel={vi.fn()} onSave={onSave} policy={null} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Deployment Status' }))
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: 'Prod deploys' },
    })
    fireEvent.click(screen.getByRole('combobox', { name: /Environment/ }))
    fireEvent.click(await screen.findByRole('option', { name: 'Production' }))
    for (const label of [
      'Success',
      'In progress',
      'Pending',
      'Failed',
      'Not deployed',
    ]) {
      fireEvent.change(screen.getByLabelText(label), { target: { value: '' } })
    }
    fireEvent.click(screen.getByRole('button', { name: 'Create Policy' }))
    expect(screen.getByText('Enter at least one score')).toBeInTheDocument()
    expect(onSave).not.toHaveBeenCalled()
  })
})

describe('ScoringPolicyForm edge_attribute', () => {
  it('saves an unset-URL policy for all environments', async () => {
    const onSave = vi.fn()
    render(
      <ScoringPolicyForm onCancel={vi.fn()} onSave={onSave} policy={null} />,
    )
    fireEvent.click(
      screen.getByRole('button', { name: 'Environment Attribute' }),
    )
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: 'Env URL' },
    })
    fireEvent.click(screen.getByRole('combobox', { name: /Attribute/ }))
    fireEvent.click(await screen.findByRole('option', { name: /URL/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Set or unset' }))
    fireEvent.change(screen.getByLabelText(/Missing score/), {
      target: { value: '10' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Create Policy' }))

    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(
        expect.objectContaining({
          attribute_name: 'url',
          category: 'edge_attribute',
          environment_slug: null,
          missing_score: 10,
          present_score: 100,
          range_score_map: null,
          value_score_map: null,
        }),
      ),
    )
  })

  it('saves a present score in exponent form as its value', async () => {
    const onSave = vi.fn()
    render(
      <ScoringPolicyForm onCancel={vi.fn()} onSave={onSave} policy={null} />,
    )
    fireEvent.click(
      screen.getByRole('button', { name: 'Environment Attribute' }),
    )
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: 'Env URL' },
    })
    fireEvent.click(screen.getByRole('combobox', { name: /Attribute/ }))
    fireEvent.click(await screen.findByRole('option', { name: /URL/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Set or unset' }))
    fireEvent.change(screen.getByLabelText(/Present score/), {
      target: { value: '1e2' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Create Policy' }))

    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(
        expect.objectContaining({ present_score: 100 }),
      ),
    )
  })

  it.each([
    ['mapping change', false],
    ['category change', true],
  ])(
    'ignores a hidden invalid present score after a %s',
    async (_, viaCategory) => {
      const onSave = vi.fn()
      render(
        <ScoringPolicyForm onCancel={vi.fn()} onSave={onSave} policy={null} />,
      )
      if (viaCategory) {
        fireEvent.click(screen.getByRole('button', { name: 'Presence' }))
        fireEvent.change(screen.getByLabelText(/Present score/), {
          target: { value: '' },
        })
      }
      fireEvent.click(
        screen.getByRole('button', { name: 'Environment Attribute' }),
      )
      fireEvent.change(screen.getByLabelText(/^Name/), {
        target: { value: 'Env URL' },
      })
      fireEvent.click(screen.getByRole('combobox', { name: /Attribute/ }))
      fireEvent.click(await screen.findByRole('option', { name: /URL/ }))
      if (!viaCategory) {
        fireEvent.click(screen.getByRole('button', { name: 'Set or unset' }))
        fireEvent.change(screen.getByLabelText(/Present score/), {
          target: { value: '' },
        })
      }
      fireEvent.click(screen.getByRole('button', { name: 'Value map' }))
      expect(screen.queryByLabelText(/Present score/)).not.toBeInTheDocument()
      fireEvent.change(screen.getByPlaceholderText('e.g., passing'), {
        target: { value: 'https://x' },
      })
      fireEvent.change(screen.getByPlaceholderText('100'), {
        target: { value: '90' },
      })
      fireEvent.click(screen.getByRole('button', { name: 'Create Policy' }))

      await waitFor(() =>
        expect(onSave).toHaveBeenCalledWith(
          expect.objectContaining({
            present_score: 100,
            value_score_map: { 'https://x': 90 },
          }),
        ),
      )
    },
  )

  it('requires an attribute', () => {
    const onSave = vi.fn()
    render(
      <ScoringPolicyForm onCancel={vi.fn()} onSave={onSave} policy={null} />,
    )
    fireEvent.click(
      screen.getByRole('button', { name: 'Environment Attribute' }),
    )
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: 'Env URL' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Create Policy' }))
    expect(screen.getByText('Attribute name is required')).toBeInTheDocument()
    expect(onSave).not.toHaveBeenCalled()
  })
})
