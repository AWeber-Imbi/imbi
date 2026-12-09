import { useState } from 'react'

import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'

function Theme() {
  const [value, setValue] = useState('light')
  return (
    <SegmentedControl ariaLabel="Theme" onValueChange={setValue} value={value}>
      <SegmentedControlItem value="light">Light</SegmentedControlItem>
      <SegmentedControlItem value="dark">Dark</SegmentedControlItem>
    </SegmentedControl>
  )
}

describe('SegmentedControl', () => {
  it('moves the selection with the arrow keys, wrapping', () => {
    render(<Theme />)
    const light = screen.getByRole('radio', { name: 'Light' })
    const dark = screen.getByRole('radio', { name: 'Dark' })
    light.focus()
    fireEvent.keyDown(light, { key: 'ArrowRight' })
    expect(dark).toHaveFocus()
    expect(dark).toHaveAttribute('aria-checked', 'true')
    fireEvent.keyDown(dark, { key: 'ArrowRight' })
    expect(light).toHaveFocus()
    expect(light).toHaveAttribute('aria-checked', 'true')
  })
})
