import { beforeEach, describe, expect, it, vi } from 'vitest'

import { getOperationsLogEntry } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { OperationsLogRecord } from '@/types'

import { OperationsLogLinkedEntry } from '../OperationsLogLinkedEntry'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getOperationsLogEntry: vi.fn(),
  listPluginOpsLogTemplates: vi.fn(async () => []),
}))

vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

vi.mock('../OperationsLogEntryDetails', () => ({
  OperationsLogEntryDetails: () => <p>Details</p>,
}))

const show = (projectSlug?: string) => {
  const onToggle = vi.fn()
  render(
    <OperationsLogLinkedEntry
      agentMap={new Map()}
      environmentsBySlug={new Map()}
      id="op-1"
      onToggle={onToggle}
      orgSlug="acme"
      performerDisplayNames={new Map()}
      projectsBySlug={new Map()}
      projectSlug={projectSlug}
    />,
  )
  return onToggle
}

describe('OperationsLogLinkedEntry', () => {
  beforeEach(() => {
    vi.mocked(getOperationsLogEntry).mockResolvedValue({
      description: 'Deployed 1.2.3',
      entry_type: 'Deployed',
      environment_slug: '',
      id: 'op-1',
      occurred_at: '2025-11-23T18:00:00Z',
      project_slug: 'webform',
      recorded_by: 'ana',
    } as OperationsLogRecord)
  })

  it('reads the entry by id and shows it open', async () => {
    const onToggle = show('webform')
    expect(await screen.findByText('Details')).toBeInTheDocument()
    expect(getOperationsLogEntry).toHaveBeenCalledWith(
      'acme',
      'op-1',
      expect.anything(),
    )
    fireEvent.click(screen.getByRole('button', { expanded: true }))
    expect(onToggle).toHaveBeenCalledWith('op-1')
  })

  it('shows a failed lookup and retries it', async () => {
    vi.mocked(getOperationsLogEntry).mockRejectedValueOnce(new Error('boom'))
    show()
    await screen.findByText(/Failed to load the linked entry/)
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Details')).toBeInTheDocument()
    expect(screen.queryByText(/Failed to load/)).not.toBeInTheDocument()
  })

  it('does not show an entry of another project', async () => {
    show('other')
    await waitFor(() => expect(getOperationsLogEntry).toHaveBeenCalled())
    await waitFor(() =>
      expect(screen.queryByText('Details')).not.toBeInTheDocument(),
    )
  })
})
