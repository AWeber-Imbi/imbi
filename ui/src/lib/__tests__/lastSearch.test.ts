import { describe, expect, it } from 'vitest'

import { lastSearch, recordSearch } from '../lastSearch'

describe('lastSearch', () => {
  it('returns the last query of the path', () => {
    expect(lastSearch('/a')).toBe('')
    recordSearch('/a', '?q=x')
    expect(lastSearch('/a')).toBe('?q=x')
  })

  it.each([
    ['?view=runs&q=x', '?view=runs&q=x'],
    ['?preview=runs', '?view=runs'],
    ['?view=runs-old', '?view=runs'],
    ['', '?view=runs'],
  ])('compares the name and value of the required param (%s)', (last, out) => {
    recordSearch('/b', last)
    expect(lastSearch('/b', 'view=runs')).toBe(out)
  })
})
