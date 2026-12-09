import { type ReactNode, useState } from 'react'

import { Navigate, useLocation, useNavigate } from 'react-router-dom'

import { useNavAccess } from '@/hooks/useNavAccess'
import { usePageTitle } from '@/hooks/usePageTitle'
import { canSee, type NavGate, pageForPath } from '@/lib/nav'

import { Breadcrumb } from './Breadcrumb'
import { PageActionsSlot } from './PageActions'
import { Sk } from './ui/skeleton'
import { Tabs, TabsList, TabsTrigger } from './ui/tabs'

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
  const navigate = useNavigate()
  const access = useNavAccess()
  const visible = tabs.filter((t) => canSee(t.gate, access))
  // One tab is no choice: show none.
  if (visible.length < 2) return null
  return (
    <Tabs
      onValueChange={(id) => {
        const tab = visible.find((t) => t.id === id)
        if (tab) navigate(tab.path)
      }}
      value={active}
    >
      <TabsList className="mb-6">
        {visible.map((t) => (
          <TabsTrigger key={t.id} value={t.id}>
            {t.label}
          </TabsTrigger>
        ))}
      </TabsList>
    </Tabs>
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
  loading = false,
  note,
}: {
  actions?: ReactNode
  children: ReactNode
  entity?: string
  /** The entity is loading: a skeleton in place of its title and note. */
  loading?: boolean
  note?: string
}) {
  const { pathname } = useLocation()
  const [slot, setSlot] = useState<HTMLDivElement | null>(null)
  const page = pageForPath(pathname)
  usePageTitle(entity ?? page?.label)
  const access = useNavAccess()
  if (page && !canSee(page.gate, access)) {
    return <Navigate replace to="/dashboard" />
  }
  return (
    <main>
      <div className="p-8">
        <Breadcrumb entity={entity} />
        <div className="mb-5 flex items-baseline gap-3">
          {loading ? (
            <Sk className="self-center" h={32} r={6} w={240} />
          ) : (
            <>
              <h1 className="text-primary text-2xl font-semibold">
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
