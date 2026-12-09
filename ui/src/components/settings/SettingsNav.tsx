import { useCallback, useEffect, useRef, useState } from 'react'

import { useLocation } from 'react-router-dom'

import { ChevronRight, Search } from 'lucide-react'

import { SideNavHeading, SideNavLink } from '@/components/SideNav'
import { Input } from '@/components/ui/input'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useNavAccess } from '@/hooks/useNavAccess'
import { useUiPreferences } from '@/hooks/useUiPreferences'
import { canSee, SETTINGS_PAGES, type SettingsPage } from '@/lib/nav'
import { cn } from '@/lib/utils'

/**
 * The Settings nav: "Find a setting", then the Personal, Organization
 * and Platform scopes. A group of a scope is an accordion; the group of
 * the open page starts open. While a filter is typed, every group that
 * matches shows open.
 */
export function SettingsNav() {
  const { pathname } = useLocation()
  const access = useNavAccess()
  const { selectedOrganization } = useOrganization()
  const [filter, setFilter] = useState('')
  const visible = SETTINGS_PAGES.filter((p) => canSee(p.gate, access))
  const current = settingsPageFor(pathname, visible)
  // The open groups are part of the `ui` preference, in every browser.
  const { prefs, toggle } = useUiPreferences()
  const openGroups = prefs.settings_open_groups
  const setGroupOpen = useCallback(
    (key: string, open: boolean) => toggle('settings_open_groups', key, open),
    [toggle],
  )
  // Moving to a page of a closed group opens it, once per page move.
  const currentKey = current?.group ? groupKey(current) : null
  const openedFor = useRef<null | string>(null)
  useEffect(() => {
    // A page with no group is a move too, so a return opens the group.
    if (openedFor.current === currentKey) return
    openedFor.current = currentKey
    if (currentKey && !openGroups.includes(currentKey))
      setGroupOpen(currentKey, true)
  }, [currentKey, openGroups, setGroupOpen])
  const groups = { onSetOpen: setGroupOpen, open: openGroups }
  const text = filter.trim().toLowerCase()
  const shown = text
    ? visible.filter((p) => p.label.toLowerCase().includes(text))
    : visible
  return (
    <>
      <div className="relative mb-3">
        <Search className="text-tertiary pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2" />
        <Input
          aria-label="Find a setting"
          className="h-8 pl-8 text-sm"
          onChange={(e) => setFilter(e.target.value)}
          placeholder="Find a setting"
          value={filter}
        />
      </div>
      <nav aria-label="Settings">
        <Scope
          current={current}
          expandAll={!!text}
          groups={groups}
          pages={shown.filter((p) => p.scope === 'personal')}
          title="Personal"
        />
        <Scope
          current={current}
          expandAll={!!text}
          groups={groups}
          pages={shown.filter((p) => p.scope === 'organization')}
          title={`Organization · ${selectedOrganization?.name ?? ''}`}
        />
        <Scope
          current={current}
          expandAll={!!text}
          groups={groups}
          pages={shown.filter((p) => p.scope === 'platform')}
          title="Platform · admins"
        />
      </nav>
    </>
  )
}

/** One group of a scope: a button that opens its pages, A-Z. */
function Group({
  current,
  expandAll,
  label,
  onSetOpen,
  open,
  pages,
}: {
  current: SettingsPage | undefined
  expandAll: boolean
  label: string
  onSetOpen: (open: boolean) => void
  open: boolean
  pages: SettingsPage[]
}) {
  const expanded = expandAll || open
  return (
    <div>
      <button
        aria-expanded={expanded}
        className="text-secondary hover:bg-secondary hover:text-primary flex w-full items-center rounded-md px-2 py-1.5 text-left text-sm"
        // A filter shows every group open; a click then saves nothing.
        disabled={expandAll}
        onClick={() => onSetOpen(!expanded)}
        type="button"
      >
        <span className="flex-1">{label}</span>
        <ChevronRight
          className={cn(
            'text-tertiary size-3.5 transition-transform',
            expanded && 'rotate-90',
          )}
        />
      </button>
      {expanded && (
        <div className="border-tertiary ml-2 border-l pl-2">
          {pages.map((p) => (
            <SideNavLink current={p === current} key={p.path} to={p.path}>
              {p.label}
            </SideNavLink>
          ))}
        </div>
      )}
    </div>
  )
}

/** The key of the group of `page` in `settings_open_groups`. */
function groupKey(page: Pick<SettingsPage, 'group' | 'scope'>): string {
  return `${page.scope}.${page.group}`
}

/** One scope: the pages with no group, then its groups in registry order. */
function Scope({
  current,
  expandAll,
  groups: { onSetOpen, open },
  pages,
  title,
}: {
  current: SettingsPage | undefined
  expandAll: boolean
  groups: {
    onSetOpen: (key: string, open: boolean) => void
    open: string[]
  }
  pages: SettingsPage[]
  title: string
}) {
  if (pages.length === 0) return null
  const groups = [...new Set(pages.map((p) => p.group ?? ''))]
  const sorted = (group: string) =>
    pages
      .filter((p) => (p.group ?? '') === group)
      .sort((a, b) => a.label.localeCompare(b.label))
  return (
    <div className="pb-4">
      <SideNavHeading>{title}</SideNavHeading>
      {groups.map((group) =>
        group ? (
          <Group
            current={current}
            expandAll={expandAll}
            key={group}
            label={group}
            onSetOpen={(o) =>
              onSetOpen(groupKey({ group, scope: pages[0].scope }), o)
            }
            open={open.includes(groupKey({ group, scope: pages[0].scope }))}
            pages={sorted(group)}
          />
        ) : (
          sorted('').map((p) => (
            <SideNavLink current={p === current} key={p.path} to={p.path}>
              {p.label}
            </SideNavLink>
          ))
        ),
      )}
    </div>
  )
}

/** The Settings page that owns `pathname`, if the user can open it. */
function settingsPageFor(
  pathname: string,
  pages: SettingsPage[],
): SettingsPage | undefined {
  return pages.find(
    (p) => pathname === p.path || pathname.startsWith(`${p.path}/`),
  )
}
