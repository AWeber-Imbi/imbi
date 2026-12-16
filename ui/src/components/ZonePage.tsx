import { type ReactNode, useState } from 'react'

import { Link, Navigate, useLocation } from 'react-router-dom'

import { useNavAccess } from '@/hooks/useNavAccess'
import { usePageTitle } from '@/hooks/usePageTitle'
import { canSee, type NavGate, pageForPath } from '@/lib/nav'
import { cn } from '@/lib/utils'

import { Breadcrumb } from './Breadcrumb'
import { PageActionsSlot } from './PageActions'
import { Sk } from './ui/skeleton'

interface PageTab {
  gate?: NavGate
  id: string
  label: string
  path: string
}

/**
 * The tabs of a page. Each tab is a URL; the caller renders the content
 * of `active`. Tabs the user cannot open are not shown, and the strip
 * is not shown when fewer than two tabs are left.
 */
export function PageTabs({
  active,
  tabs,
}: {
  active: string
  tabs: PageTab[]
}) {
  const access = useNavAccess()
  const visible = tabs.filter((t) => canSee(t.gate, access))
  // One tab is no choice: show none.
  if (visible.length < 2) return null
  // Each tab is a route, so the strip is links in a nav, not ARIA tabs:
  // the caller renders no tab panels.
  return (
    <nav
      aria-label="Page sections"
      className="border-muted-foreground text-muted-foreground mb-6 flex h-10 w-full items-end gap-6 border-b"
    >
      {visible.map((t) => {
        const current = t.id === active
        return (
          <Link
            aria-current={current ? 'page' : undefined}
            className={cn(
              '-mb-px inline-flex items-center border-b-2 border-transparent px-1 pt-1 pb-2 text-sm font-medium whitespace-nowrap transition-colors',
              'hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none',
              current && 'border-amber-500 text-amber-600',
            )}
            key={t.id}
            to={t.path}
          >
            {t.label}
          </Link>
        )
      })}
    </nav>
  )
}

/**
 * A page of a zone: breadcrumb, the page label and note from the nav
 * registry, and the content. A page of one entity (a team) gives its
 * name and note instead. A user the page gate does not admit goes to
 * the dashboard.
 */
export function ZonePage({
  actions,
  children,
  entity,
  fill = false,
  loading = false,
  note,
}: {
  actions?: ReactNode
  children: ReactNode
  entity?: string
  /**
   * The page fills the viewport under the top chrome (--app-top) with a
   * one-line title; the content takes the height left (`flex-1`).
   */
  fill?: boolean
  /** The entity is loading: a skeleton in place of its title and note. */
  loading?: boolean
  note?: string
}) {
  const { pathname } = useLocation()
  const [slot, setSlot] = useState<HTMLDivElement | null>(null)
  const page = pageForPath(pathname)
  usePageTitle(entity ?? page?.label)
  const access = useNavAccess()
  // While the log sources load, the gate is unresolved: render the page
  // (it shows its own loading state) and do not redirect yet.
  const gateAccess = access.logSourcesPending
    ? { ...access, hasLogSources: true }
    : access
  if (page && !canSee(page.gate, gateAccess)) {
    return <Navigate replace to="/dashboard" />
  }
  return (
    <main className={cn(fill && 'h-[calc(100vh-var(--app-top))]')}>
      <div className={cn('p-8', fill && 'flex h-full flex-col')}>
        <Breadcrumb entity={entity} />
        <div className="mb-5 flex items-baseline gap-3">
          {loading ? (
            <Sk className="self-center" h={32} r={6} w={240} />
          ) : (
            <>
              <h1
                className={cn(
                  'text-primary text-2xl font-semibold',
                  fill && 'truncate',
                )}
              >
                {entity ?? page?.label}
              </h1>
              <span className="text-tertiary text-sm">
                {entity === undefined ? page?.note : note}
              </span>
            </>
          )}
          {/* PageCreateButton adds the page's create button here. */}
          <div className="ml-auto flex gap-2" ref={setSlot}>
            {actions}
          </div>
        </div>
        <PageActionsSlot.Provider value={slot}>
          {children}
        </PageActionsSlot.Provider>
      </div>
    </main>
  )
}
