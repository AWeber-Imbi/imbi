import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { listSlackChannels } from '@/api/endpoints'

import { SlackChannelPicker, SlackChannelsPicker } from '../SlackChannelPicker'

vi.mock('@/api/endpoints', () => ({ listSlackChannels: vi.fn() }))

function show(value: string, onChange = vi.fn()) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SlackChannelPicker onChange={onChange} orgSlug="acme" value={value} />
    </QueryClientProvider>,
  )
  return onChange
}

describe('SlackChannelPicker', () => {
  it('shows a stored name as its channel and gives the ID of a pick', async () => {
    vi.mocked(listSlackChannels).mockResolvedValue({
      channels: [
        { id: 'C1', name: 'deploys' },
        { id: 'C2', name: 'ops' },
      ],
    })
    const onChange = show('ops')
    await screen.findByText('#ops')
    fireEvent.click(screen.getByRole('combobox'))
    fireEvent.click(await screen.findByText('#deploys'))
    expect(onChange).toHaveBeenCalledWith('C1')
  })

  it('takes a typed value when the list does not load', async () => {
    vi.mocked(listSlackChannels).mockRejectedValue(new Error('403'))
    const onChange = show('')
    fireEvent.click(screen.getByRole('combobox'))
    fireEvent.change(screen.getByPlaceholderText('Search...'), {
      target: { value: 'G0PRIVATE1' },
    })
    fireEvent.click(await screen.findByText('Use “G0PRIVATE1”'))
    expect(onChange).toHaveBeenCalledWith('G0PRIVATE1')
  })

  it('keeps one chip for a name typed with and without #', async () => {
    vi.mocked(listSlackChannels).mockRejectedValue(new Error('403'))
    const onChange = vi.fn()
    render(
      <QueryClientProvider client={new QueryClient()}>
        <SlackChannelsPicker
          onChange={onChange}
          orgSlug="acme"
          value={['ops']}
        />
      </QueryClientProvider>,
    )
    fireEvent.click(screen.getByRole('combobox'))
    fireEvent.change(screen.getByPlaceholderText('Search...'), {
      target: { value: '#ops' },
    })
    fireEvent.click(await screen.findByText('Use “#ops”'))
    expect(onChange).toHaveBeenCalledWith(['ops'])
  })
})
