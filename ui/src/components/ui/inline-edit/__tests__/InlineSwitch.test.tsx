import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { act, fireEvent, render, screen, waitFor } from '@/test/utils'

import { InlineSwitch } from '../InlineSwitch'

describe('InlineSwitch', () => {
  it('commits the toggled value', async () => {
    const onCommit = vi.fn().mockResolvedValue(undefined)
    render(<InlineSwitch onCommit={onCommit} value={false} />)
    await userEvent.click(screen.getByText('False'))
    await userEvent.click(await screen.findByRole('switch'))
    await waitFor(() => expect(onCommit).toHaveBeenCalledWith(true))
  })

  it('commits when mousedown blurs the switch, as Safari does', async () => {
    const onCommit = vi.fn().mockResolvedValue(undefined)
    render(<InlineSwitch onCommit={onCommit} value={false} />)
    await userEvent.click(screen.getByText('False'))
    const toggle = await screen.findByRole('switch')
    // Safari does not focus a <button> on click; mousedown moves focus to
    // <body> instead, unless the mousedown's default is prevented.
    if (fireEvent.mouseDown(toggle)) act(() => toggle.blur())
    fireEvent.mouseUp(toggle)
    fireEvent.click(toggle)
    await waitFor(() => expect(onCommit).toHaveBeenCalledWith(true))
  })

  it('does not enter edit mode when readOnly', async () => {
    render(<InlineSwitch onCommit={vi.fn()} readOnly value />)
    await userEvent.click(screen.getByText('True'))
    expect(screen.queryByRole('switch')).not.toBeInTheDocument()
  })
})
