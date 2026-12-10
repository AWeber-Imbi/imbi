import { useCallback } from 'react'

import { usePreference } from './usePreference'

/** The `ui` preference: the web UI layout of the user, in every browser. */
export interface UiPreferences {
  /** The sidebar zone groups that the user closed. */
  closed_groups: string[]
  /** The status palette: `red_green` shows blue in place of green;
   *  `blue_yellow` shows violet in place of blue and a stronger red. */
  color_vision: 'blue_yellow' | 'default' | 'red_green'
  /** The main navigation: the top bar or the sidebar. */
  nav: 'side' | 'top'
  /** The sidebar shows icons only. */
  rail: boolean
  /** The Settings nav groups that are open, as `<scope>.<group>`. */
  settings_open_groups: string[]
}

type GroupList = 'closed_groups' | 'settings_open_groups'

export function useUiPreferences() {
  const { isLoaded, update, value } = usePreference('ui', parse)
  // A failed save shows the stored value again, so errors are dropped.
  const save = useCallback(
    (apply: (p: UiPreferences) => UiPreferences) =>
      void update(apply).catch(() => undefined),
    [update],
  )
  return {
    /** The server value has been read (until then `prefs` is the cache or the defaults). */
    isLoaded,
    prefs: value,
    /** Change some fields. */
    set: useCallback(
      (change: Partial<UiPreferences>) => save((p) => ({ ...p, ...change })),
      [save],
    ),
    /** Add `id` to the list `field` (`on`), or remove it. */
    toggle: useCallback(
      (field: GroupList, id: string, on: boolean) =>
        save((p) => ({
          ...p,
          [field]: on
            ? [...new Set([...p[field], id])]
            : p[field].filter((g) => g !== id),
        })),
      [save],
    ),
  }
}

function parse(raw: unknown): UiPreferences {
  const { closed_groups, color_vision, nav, rail, settings_open_groups } =
    (raw ?? {}) as Partial<UiPreferences>
  return {
    closed_groups: strings(closed_groups),
    color_vision:
      color_vision === 'red_green' || color_vision === 'blue_yellow'
        ? color_vision
        : 'default',
    nav: nav === 'side' ? 'side' : 'top',
    rail: rail === true,
    settings_open_groups: strings(settings_open_groups),
  }
}

function strings(raw: unknown): string[] {
  return Array.isArray(raw) ? raw.filter((g) => typeof g === 'string') : []
}
