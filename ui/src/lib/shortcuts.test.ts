import { describe, expect, it } from 'vitest'

import {
  DEFAULT_PREFS,
  fitCount,
  fitLabel,
  MAX_LABEL,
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

  it('keeps only in-app paths: no URL, scheme or //host', () => {
    const parsed = parsePrefs({
      items: [
        item('ok'),
        item('scheme', { href: 'javascript:alert(1)' }),
        item('host', { href: '//evil.example/x' }),
        item('backslash', { href: '/\\evil.example/x' }),
        item('relative', { href: 'projects' }),
        item('kind', { kind: 'other' as Shortcut['kind'] }),
        { id: 'partial' },
        item('http', { href: 'http://example.com/' }),
        item('https', { href: 'https://example.com/' }),
        { ...item('link'), kind: 'link' },
        item('view', { href: '/projects?team=platform', kind: 'view' }),
      ],
      mode: 'label',
      visible: true,
    })
    expect(parsed?.items.map((s) => s.id)).toEqual(['ok', 'view'])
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

describe('fitLabel', () => {
  it('cuts by code points and never splits an emoji', () => {
    const cut = fitLabel(`${'a'.repeat(MAX_LABEL - 1)}😀😀`)
    expect(Array.from(cut)).toHaveLength(MAX_LABEL)
    expect(cut.endsWith('😀')).toBe(true)
    expect(fitLabel('😀'.repeat(150))).toBe('😀'.repeat(150))
  })
})
