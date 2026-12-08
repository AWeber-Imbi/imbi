import {
  createContext,
  type ReactNode,
  useContext,
  useMemo,
  useState,
} from 'react'

import { useStoredState } from '@/components/agents/useStoredState'
import {
  DEFAULT_PREFS,
  MAX_SHORTCUTS,
  moveIndex,
  moveItem,
  parsePrefs,
  pinItem,
  type Shortcut,
  type ShortcutPrefs,
} from '@/lib/shortcuts'

export type Shortcuts = ReturnType<typeof useShortcutState>

function useShortcutState(orgSlug: string) {
  const [prefs, setPrefs] = useStoredState(
    `shortcuts.${orgSlug}`,
    DEFAULT_PREFS,
    parsePrefs,
  )
  const [customizing, setCustomizing] = useState(false)
  return useMemo(
    () => ({
      customize: setCustomizing,
      customizing,
      pin: (item: Omit<Shortcut, 'id'>) => setPrefs((p) => pinItem(p, item)),
      pinnedHref: (href: string) =>
        prefs.items.find((s) => s.href === href) ?? null,
      prefs,
      rename: (id: string, label: string) =>
        setPrefs((p) => ({
          ...p,
          items: p.items.map((s) => (s.id === id ? { ...s, label } : s)),
        })),
      reorder: (from: number, to: number) =>
        setPrefs((p) => ({ ...p, items: moveIndex(p.items, from, to) })),
      reset: () => setPrefs(DEFAULT_PREFS),
      /** Put `item` back at `index`, as Undo after an unpin. */
      restore: (item: Shortcut, index: number) =>
        setPrefs((p) => {
          if (p.items.some((s) => s.href === item.href)) return p
          if (p.items.length >= MAX_SHORTCUTS) return p
          const items = [...p.items]
          items.splice(index, 0, item)
          return { ...p, items }
        }),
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
      unpinHref: (href: string) =>
        setPrefs((p) => ({
          ...p,
          items: p.items.filter((s) => s.href !== href),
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
