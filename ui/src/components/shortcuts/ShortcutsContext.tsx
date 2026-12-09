import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import { usePreference } from '@/hooks/usePreference'
import { isRecord } from '@/lib/json'
import {
  DEFAULT_PREFS,
  fitLabel,
  moveIndex,
  moveItem,
  parsePrefs,
  pinItem,
  type Shortcut,
  type ShortcutPrefs,
} from '@/lib/shortcuts'
import { storage } from '@/lib/storage'

export type Shortcuts = ReturnType<typeof useShortcutState>

/** The stored `shortcuts` preference: the prefs by organization slug. */
interface ShortcutsDoc {
  orgs: Record<string, unknown>
}

function parseDoc(raw: unknown): ShortcutsDoc {
  const orgs = (raw as null | Partial<ShortcutsDoc>)?.orgs
  return { orgs: isRecord(orgs) ? (orgs as ShortcutsDoc['orgs']) : {} }
}

function useShortcutState(orgSlug: string) {
  const { isLoaded, update, value } = usePreference('shortcuts', parseDoc)
  const stored = value.orgs[orgSlug]
  const prefs = useMemo(
    () => (stored === undefined ? null : parsePrefs(stored)) ?? DEFAULT_PREFS,
    [stored],
  )
  const setPrefs = useCallback(
    (apply: ((p: ShortcutPrefs) => ShortcutPrefs) | ShortcutPrefs) =>
      void update((doc) => {
        const current = parsePrefs(doc.orgs[orgSlug]) ?? DEFAULT_PREFS
        const next = typeof apply === 'function' ? apply(current) : apply
        return { orgs: { ...doc.orgs, [orgSlug]: next } }
      }).catch(() => undefined),
    [orgSlug, update],
  )
  // Once: move the shortcuts this browser kept before the server kept
  // them, unless the server has some for this org. The local copy goes
  // only after the write; a failed write tries again on the next load.
  const migrating = useRef(false)
  useEffect(() => {
    const key = `shortcuts.${orgSlug}`
    const raw = storage.getItem(key)
    if (!isLoaded || migrating.current || raw === null) return
    if (stored !== undefined) return storage.removeItem(key)
    let local: null | ShortcutPrefs | undefined = null
    try {
      local = parsePrefs(JSON.parse(raw))
    } catch {
      // Not JSON: nothing to move.
    }
    if (!local) return storage.removeItem(key)
    migrating.current = true
    update((doc) =>
      doc.orgs[orgSlug] === undefined
        ? { orgs: { ...doc.orgs, [orgSlug]: local } }
        : doc,
    )
      .then(() => storage.removeItem(key))
      .catch(() => undefined)
  }, [isLoaded, orgSlug, stored, update])
  // 'tour': the First Look tour opened the dialog and keeps focus.
  const [customizing, setCustomizing] = useState<'tour' | boolean>(false)
  return useMemo(
    () => ({
      customize: setCustomizing,
      customizing,
      pin: (item: Omit<Shortcut, 'id'>) => {
        // One id for every pass of the change (the shown value, the save
        // and its retries), so an unpin made before the save ends finds it.
        const id = crypto.randomUUID()
        setPrefs((p) => pinItem(p, { ...item, id }))
      },
      pinnedHref: (href: string) =>
        prefs.items.find((s) => s.href === href) ?? null,
      prefs,
      rename: (id: string, label: string) =>
        setPrefs((p) => ({
          ...p,
          items: p.items.map((s) =>
            s.id === id ? { ...s, label: fitLabel(label) } : s,
          ),
        })),
      // By id: a save that conflicts applies this again to the newer
      // list, where the indexes may differ.
      reorder: (id: string, overId: string) =>
        setPrefs((p) => {
          const from = p.items.findIndex((s) => s.id === id)
          const to = p.items.findIndex((s) => s.id === overId)
          return from < 0 || to < 0
            ? p
            : { ...p, items: moveIndex(p.items, from, to) }
        }),
      reset: () => setPrefs(DEFAULT_PREFS),
      setMode: (mode: ShortcutPrefs['mode']) =>
        setPrefs((p) => ({ ...p, mode })),
      setVisible: (visible: boolean) => setPrefs((p) => ({ ...p, visible })),
      shift: (id: string, delta: number) =>
        setPrefs((p) => moveItem(p, id, delta)),
      unpin: (id: string) =>
        setPrefs((p) => ({
          ...p,
          items: p.items.filter((s) => s.id !== id),
        })),
    }),
    [customizing, prefs, setPrefs],
  )
}

const ShortcutsContext = createContext<null | Shortcuts>(null)

/**
 * The shortcut state of the signed-in shell. Keyed by organization, so
 * a switch reads that organization's shortcuts.
 */
export function ShortcutsProvider({
  children,
  orgSlug,
}: {
  children: ReactNode
  orgSlug: string
}) {
  return (
    <Provider key={orgSlug} orgSlug={orgSlug}>
      {children}
    </Provider>
  )
}

/** The shortcut state; null outside the shell (and in most tests). */
export function useShortcuts(): null | Shortcuts {
  return useContext(ShortcutsContext)
}

function Provider({
  children,
  orgSlug,
}: {
  children: ReactNode
  orgSlug: string
}) {
  const value = useShortcutState(orgSlug)
  return (
    <ShortcutsContext.Provider value={value}>
      {children}
    </ShortcutsContext.Provider>
  )
}
