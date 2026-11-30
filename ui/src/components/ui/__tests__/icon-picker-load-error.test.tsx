import { describe, expect, it, vi } from 'vitest'

import { IconPicker } from '@/components/ui/icon-picker'
import { iconRegistry } from '@/lib/icon-registry'
import { fireEvent, render, screen } from '@/test/utils'

describe('IconPicker when icon sets fail to load', () => {
  it('stops loading and says which sets did not load', async () => {
    vi.spyOn(iconRegistry, 'loadSet').mockRejectedValue(new Error('offline'))
    render(<IconPicker onChange={vi.fn()} />)
    fireEvent.click(
      screen.getByRole('button', {
        name: 'Icon preview: none. Choose an icon',
      }),
    )
    expect(
      await screen.findByText(
        'The icons did not load. Reopen the picker to try again.',
      ),
    ).toBeInTheDocument()
    expect(screen.getByText(/sets did not load$/)).toBeInTheDocument()
    expect(screen.queryByText('Loading icons…')).toBeNull()
  })
})
