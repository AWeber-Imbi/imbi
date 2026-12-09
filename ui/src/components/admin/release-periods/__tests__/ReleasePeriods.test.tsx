import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { describe, expect, it, vi } from 'vitest'

import * as releasePeriods from '@/api/releasePeriods'
import type {
  PendingReleaseApproval,
  ReleasePeriod,
} from '@/api/releasePeriods'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Environment } from '@/types'

import { ApprovalsTab } from '../ApprovalsTab'
import { PeriodFormDialog } from '../PeriodFormDialog'
import { PeriodsTab } from '../PeriodsTab'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/releasePeriods', async (original) => ({
  ...(await original<typeof releasePeriods>()),
  approveReleases: vi.fn().mockResolvedValue([]),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

const environments = [
  {
    label_color: '#6B9A3F',
    name: 'Production',
    slug: 'production',
    sort_order: 3,
  },
  { label_color: '#C9A227', name: 'Staging', slug: 'staging', sort_order: 2 },
] as Environment[]

const withQuery = (ui: React.ReactNode) =>
  render(
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>,
  )

describe('PeriodFormDialog', () => {
  const renderForm = (period: null | ReleasePeriod = null) => {
    const onSave = vi.fn()
    render(
      <PeriodFormDialog
        environments={environments}
        isSaving={false}
        onClose={vi.fn()}
        onSave={onSave}
        period={period}
        timezone="America/New_York"
      />,
    )
    return onSave
  }

  it('needs a name, dates in order, and an environment', () => {
    const onSave = renderForm()
    const save = screen.getByRole('button', { name: 'Save period' })
    expect(save).toBeDisabled()
    fireEvent.change(screen.getByLabelText(/Name/), {
      target: { value: 'Freeze' },
    })
    fireEvent.change(screen.getByLabelText(/Start date/), {
      target: { value: '2026-12-05' },
    })
    fireEvent.change(screen.getByLabelText(/End date/), {
      target: { value: '2026-12-01' },
    })
    fireEvent.click(screen.getByRole('checkbox', { name: 'Production' }))
    expect(save).toBeDisabled() // end before start
    fireEvent.change(screen.getByLabelText(/End date/), {
      target: { value: '2026-12-09' },
    })
    expect(save).toBeEnabled()
    fireEvent.click(save)
    expect(onSave).toHaveBeenCalledWith({
      description: null,
      end_date: '2026-12-09',
      environments: ['production'],
      name: 'Freeze',
      start_date: '2026-12-05',
    })
  })

  it('keeps the dates and environments of an ended period', () => {
    renderForm({
      created_at: '2026-01-01T00:00:00Z',
      created_by: 'admin',
      end_date: '2026-10-16',
      environments: ['production'],
      id: 'p1',
      name: 'Launch',
      slug: 'launch',
      start_date: '2026-10-14',
      state: 'past',
    })
    expect(screen.getByLabelText(/Start date/)).toBeDisabled()
    expect(screen.getByLabelText(/End date/)).toBeDisabled()
    expect(screen.getByRole('checkbox', { name: 'Production' })).toBeDisabled()
    expect(screen.getByLabelText(/Name/)).toBeEnabled()
  })
})

describe('ApprovalsTab', () => {
  const row = (id: string, sha: string): PendingReleaseApproval => ({
    current: { committish: '0000000', tag: 'v1.0.0' },
    environment: { name: 'Production', slug: 'production' },
    from: { committish: sha, tag: 'v9.9.9' },
    from_environment: { name: 'Staging', slug: 'staging' },
    periods: [{ ends: '2026-12-02', name: 'Freeze', slug: 'freeze' }],
    project: { id, name: id, slug: id },
  })

  it('approves the selected rows with one reason', async () => {
    withQuery(
      <ApprovalsTab
        approved={[]}
        canWrite
        counts={() => ({ approved: 0, pending: 0 })}
        error={null}
        includeUpcoming={false}
        invalidate={vi.fn()}
        loading={false}
        onIncludeUpcoming={vi.fn()}
        orgSlug="acme"
        pending={[row('api', 'aaaaaaa'), row('web', 'bbbbbbb')]}
        periods={[]}
        projectId={null}
        timezone="UTC"
      />,
    )
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select api' }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select web' }))
    fireEvent.click(
      screen.getByRole('button', { name: 'Approve selected (2)' }),
    )
    const approve = screen.getByRole('button', { name: 'Approve' })
    expect(approve).toBeDisabled() // a reason is required
    fireEvent.change(screen.getByLabelText(/Reason/), {
      target: { value: 'incident fix' },
    })
    fireEvent.click(approve)
    await waitFor(() =>
      expect(releasePeriods.approveReleases).toHaveBeenCalledWith(
        'acme',
        [
          {
            committish: 'aaaaaaa',
            environment: 'production',
            project_id: 'api',
            tag: null,
          },
          {
            committish: 'bbbbbbb',
            environment: 'production',
            project_id: 'web',
            tag: null,
          },
        ],
        'incident fix',
      ),
    )
  })

  it('approves one change as a Release tag', async () => {
    withQuery(
      <ApprovalsTab
        approved={[]}
        canWrite
        counts={() => ({ approved: 0, pending: 0 })}
        error={null}
        includeUpcoming={false}
        invalidate={vi.fn()}
        loading={false}
        onIncludeUpcoming={vi.fn()}
        orgSlug="acme"
        pending={[row('api', 'aaaaaaa')]}
        periods={[]}
        projectId={null}
        timezone="UTC"
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    expect(screen.getByLabelText(/Release tag/)).toHaveValue('')
    fireEvent.change(screen.getByLabelText(/Release tag/), {
      target: { value: ' v2.45.3 ' },
    })
    fireEvent.change(screen.getByLabelText(/Reason/), {
      target: { value: 'incident fix' },
    })
    fireEvent.click(screen.getAllByRole('button', { name: 'Approve' }).at(-1)!)
    await waitFor(() =>
      expect(releasePeriods.approveReleases).toHaveBeenCalledWith(
        'acme',
        [
          {
            committish: 'aaaaaaa',
            environment: 'production',
            project_id: 'api',
            tag: 'v2.45.3',
          },
        ],
        'incident fix',
      ),
    )
  })

  it('filters pending rows by the Team header facet', () => {
    withQuery(
      <ApprovalsTab
        approved={[]}
        canWrite
        counts={() => ({ approved: 0, pending: 0 })}
        error={null}
        includeUpcoming={false}
        invalidate={vi.fn()}
        loading={false}
        onIncludeUpcoming={vi.fn()}
        orgSlug="acme"
        pending={[
          { ...row('api', 'aaaaaaa'), team: { name: 'Core', slug: 'core' } },
          { ...row('web', 'bbbbbbb'), team: { name: 'Web', slug: 'web' } },
        ]}
        periods={[]}
        projectId={null}
        timezone="UTC"
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Team' }))
    fireEvent.click(screen.getByRole('checkbox', { name: /^Core/ }))
    expect(screen.getByRole('checkbox', { name: 'Select api' })).toBeVisible()
    expect(
      screen.queryByRole('checkbox', { name: 'Select web' }),
    ).not.toBeInTheDocument()
  })
})

describe('PeriodsTab', () => {
  const period = (name: string, state: string): ReleasePeriod =>
    ({
      end_date: '2026-12-31',
      environments: ['production'],
      id: name,
      name,
      slug: name.toLowerCase(),
      start_date: '2026-12-01',
      state,
    }) as ReleasePeriod

  it('filters periods by the State header facet', () => {
    withQuery(
      <PeriodsTab
        canWrite
        counts={() => ({ approved: 0, pending: 0 })}
        environments={environments}
        error={null}
        invalidate={vi.fn()}
        loading={false}
        orgSlug="acme"
        periods={[period('Freeze', 'active'), period('Holiday', 'past')]}
        timezone="UTC"
      />,
    )
    expect(
      screen.getByRole('button', { name: /New release period/ }),
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Filter by State' }))
    fireEvent.click(screen.getByRole('checkbox', { name: /^Ended/ }))
    expect(screen.getByText('Holiday')).toBeInTheDocument()
    expect(screen.queryByText('Freeze')).not.toBeInTheDocument()
  })
})
