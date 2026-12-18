import { describe, expect, it, vi } from 'vitest'

import { approveDeploy } from '@/api/deployApprovals'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { DeployApprovalCard } from '../DeployApprovalCard'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/deployApprovals', () => ({ approveDeploy: vi.fn() }))

describe('DeployApprovalCard', () => {
  it('approves the commit with the reason, then closes', async () => {
    vi.mocked(approveDeploy).mockResolvedValue({} as never)
    const onDone = vi.fn()
    render(
      <DeployApprovalCard
        environment="production"
        onDone={onDone}
        orgSlug="acme"
        projectId="p1"
        sha={'a'.repeat(40)}
      />,
    )
    expect(screen.getByText('aaaaaaa')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Reason'), {
      target: { value: 'Outage' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(approveDeploy).toHaveBeenCalledWith('acme', 'p1', {
      committish: 'a'.repeat(40),
      environment: 'production',
      reason: 'Outage',
    })
  })
})
