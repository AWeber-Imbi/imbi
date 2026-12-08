// The personal shortcut bar. The preferences live in this browser
// only, one set per organization; there is no API for them yet.

export interface Shortcut {
  /** An app path (`/projects?x=1`) or, for a link, an http(s) URL. */
  href: string
  id: string
  kind: ShortcutKind
  label: string
}

export type ShortcutKind = 'link' | 'page' | 'project' | 'view'

export interface ShortcutPrefs {
  items: Shortcut[]
  mode: 'icon' | 'label'
  visible: boolean
}

export const MAX_SHORTCUTS = 20

export const DEFAULT_PREFS: ShortcutPrefs = {
  items: [],
  mode: 'label',
  visible: true,
}

const KINDS: ShortcutKind[] = ['link', 'page', 'project', 'view']

/** `url` when it is an absolute http(s) URL, otherwise null. */
export function externalUrl(url: string): null | string {
  try {
    const parsed = new URL(url.trim())
    return parsed.protocol === 'http:' || parsed.protocol === 'https:'
      ? parsed.href
      : null
  } catch {
    return null
  }
}

/** An app path: one leading slash, so never `//host` or a scheme. */
const isAppPath = (href: string) => /^\/(?!\/)/.test(href)

/** `list` with the entry at `from` moved to `to`. */
export function moveIndex<T>(list: T[], from: number, to: number): T[] {
  const next = [...list]
  const [entry] = next.splice(from, 1)
  next.splice(to, 0, entry)
  return next
}

/** The prefs with item `id` moved by `delta` places (-1 left, 1 right). */
export function moveItem(
  prefs: ShortcutPrefs,
  id: string,
  delta: number,
): ShortcutPrefs {
  const from = prefs.items.findIndex((s) => s.id === id)
  const to = from + delta
  if (from < 0 || to < 0 || to >= prefs.items.length) return prefs
  return { ...prefs, items: moveIndex(prefs.items, from, to) }
}

/**
 * Stored preferences, or undefined when the value is not an object of
 * the right shape. Items that are not valid shortcuts are dropped.
 */
export function parsePrefs(raw: unknown): ShortcutPrefs | undefined {
  if (typeof raw !== 'object' || raw === null) return undefined
  const { items, mode, visible } = raw as Record<string, unknown>
  if (
    !Array.isArray(items) ||
    (mode !== 'icon' && mode !== 'label') ||
    typeof visible !== 'boolean'
  )
    return undefined
  const valid = items.filter((item): item is Shortcut => {
    if (typeof item !== 'object' || item === null) return false
    const { href, id, kind, label } = item as Record<string, unknown>
    if (
      typeof href !== 'string' ||
      typeof id !== 'string' ||
      typeof label !== 'string' ||
      !KINDS.includes(kind as ShortcutKind)
    )
      return false
    return kind === 'link' ? externalUrl(href) === href : isAppPath(href)
  })
  return { items: valid.slice(0, MAX_SHORTCUTS), mode, visible }
}

/** The prefs with `item` added at the end, unless its href is pinned. */
export function pinItem(
  prefs: ShortcutPrefs,
  item: Omit<Shortcut, 'id'>,
): ShortcutPrefs {
  if (prefs.items.length >= MAX_SHORTCUTS) return prefs
  if (prefs.items.some((s) => s.href === item.href)) return prefs
  return {
    ...prefs,
    items: [...prefs.items, { ...item, id: crypto.randomUUID() }],
  }
}

export const KIND_LABEL: Record<ShortcutKind, string> = {
  link: 'Link',
  page: 'Page',
  project: 'Project',
  view: 'Saved view',
}

// The "N more" button's width, kept free when not everything fits.
const MORE_WIDTH = 80
const GAP = 2

/**
 * How many of the shortcuts, `widths` wide, fit in `available` pixels.
 * When some do not fit, room for the "N more" button is kept.
 */
export function fitCount(widths: number[], available: number): number {
  const total = widths.reduce((sum, w) => sum + w + GAP, -GAP)
  // A row with no width is not laid out yet (or not in a browser).
  if (available <= 0 || total <= available) return widths.length
  let used = MORE_WIDTH
  let count = 0
  for (const w of widths) {
    if (used + w + GAP > available) break
    used += w + GAP
    count++
  }
  return count
}
