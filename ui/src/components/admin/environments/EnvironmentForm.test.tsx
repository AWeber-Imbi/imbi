import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { EnvironmentForm } from './EnvironmentForm'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  getEnvironmentSchema: vi.fn().mockResolvedValue(null),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useOrgResources', () => ({
  useTeams: () => ({ data: [{ name: 'Ops', slug: 'ops' }] }),
}))

describe('EnvironmentForm', () => {
  it('has no organization picker', async () => {
    const onSave = vi.fn()
    render(<EnvironmentForm onCancel={vi.fn()} onSave={onSave} />)
    expect(screen.queryByLabelText(/Organization/)).not.toBeInTheDocument()
    fireEvent.change(screen.getByLabelText(/Environment Name/), {
      target: { value: 'Production' },
    })
    fireEvent.click(
      screen.getAllByRole('button', { name: 'Create Environment' })[0],
    )
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(
        expect.objectContaining({ name: 'Production', slug: 'production' }),
      ),
    )
  })
})
