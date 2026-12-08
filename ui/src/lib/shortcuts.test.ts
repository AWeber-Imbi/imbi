import { describe, expect, it } from 'vitest'

import {
  DEFAULT_PREFS,
  externalUrl,
  fitCount,
  MAX_SHORTCUTS,
  moveItem,
  parsePrefs,
  pinItem,
  type Shortcut,
} from './shortcuts'

const item = (id: string, over: Partial<Shortcut> = {}): Shortcut => ({
  href: `/projects/${id}`,
  id,
  kind: 'project',
  label: id,
  ...over,
})

describe('parsePrefs', () => {
  it('keeps a valid value', () => {
    const prefs = { items: [item('a')], mode: 'icon', visible: false }
    expect(parsePrefs(prefs)).toEqual(prefs)
  })

  it.each([null, 'x', [], { items: [], mode: 'big', visible: true }])(
    'rejects %j, so the default applies',
    (raw) => expect(parsePrefs(raw)).toBeUndefined(),
  )

  it('drops items that are not safe shortcuts', () => {
    const parsed = parsePrefs({
      items: [
        item('ok'),
        item('scheme', { href: 'javascript:alert(1)', kind: 'link' }),
        item('host', { href: '//evil.example/x' }),
        item('kind', { kind: 'other' as Shortcut['kind'] }),
        { id: 'partial' },
        item('web', { href: 'https://example.com/', kind: 'link' }),
      ],
      mode: 'label',
      visible: true,
    })
    expect(parsed?.items.map((s) => s.id)).toEqual(['ok', 'web'])
  })

  it('keeps at most the cap', () => {
    const items = Array.from({ length: 25 }, (_, i) => item(`p${i}`))
    const parsed = parsePrefs({ items, mode: 'label', visible: true })
    expect(parsed?.items).toHaveLength(MAX_SHORTCUTS)
  })
})

describe('pin, unpin and reorder helpers', () => {
  it('pins once per href and stops at the cap', () => {
    const once = pinItem(DEFAULT_PREFS, {
      href: '/teams',
      kind: 'page',
      label: 'Teams',
    })
    expect(once.items).toHaveLength(1)
    expect(
      pinItem(once, { href: '/teams', kind: 'page', label: 'Again' }),
    ).toBe(once)
    const full = {
      ...DEFAULT_PREFS,
      items: Array.from({ length: MAX_SHORTCUTS }, (_, i) => item(`p${i}`)),
    }
    expect(pinItem(full, { href: '/x', kind: 'page', label: 'X' })).toBe(full)
  })

  it('moves an item and ignores a move past either end', () => {
    const prefs = { ...DEFAULT_PREFS, items: [item('a'), item('b'), item('c')] }
    const ids = (p: typeof prefs) => p.items.map((s) => s.id)
    expect(ids(moveItem(prefs, 'c', -1))).toEqual(['a', 'c', 'b'])
    expect(ids(moveItem(prefs, 'a', 1))).toEqual(['b', 'a', 'c'])
    expect(moveItem(prefs, 'a', -1)).toBe(prefs)
    expect(moveItem(prefs, 'c', 1)).toBe(prefs)
  })
})

describe('externalUrl', () => {
  it('accepts http(s) only', () => {
    expect(externalUrl(' https://example.com/a ')).toBe('https://example.com/a')
    expect(externalUrl('ftp://example.com')).toBeNull()
    expect(externalUrl('javascript:alert(1)')).toBeNull()
    expect(externalUrl('example.com')).toBeNull()
  })
})

describe('fitCount', () => {
  it('fits everything when there is room', () => {
    expect(fitCount([100, 100], 300)).toBe(2)
  })

  it('keeps room for the more button when some do not fit', () => {
    // 80 for "N more", then 100 + 2 per shortcut.
    expect(fitCount([100, 100, 100], 300)).toBe(2)
    expect(fitCount([100, 100, 100], 250)).toBe(1)
  })
})
