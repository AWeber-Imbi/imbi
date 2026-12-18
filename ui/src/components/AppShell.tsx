import {
  type ReactNode,
  Suspense,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react'

import { Link, Outlet, useLocation } from 'react-router-dom'

import { Menu } from 'lucide-react'
import { flushSync } from 'react-dom'

import { AppSidebar, LAST_PAGE_KEY } from '@/components/AppSidebar'
import { Navigation } from '@/components/Navigation'
import { ShortcutBar } from '@/components/shortcuts/ShortcutBar'
import { ShortcutsProvider } from '@/components/shortcuts/ShortcutsContext'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useUiPreferences } from '@/hooks/useUiPreferences'
import { recordSearch } from '@/lib/lastSearch'
import { session, storage } from '@/lib/storage'

import { AssistantPanel } from './assistant/AssistantPanel'
import { CustomizeShortcuts } from './shortcuts/CustomizeShortcuts'
import { FirstLook } from './tour/FirstLook'
import { Button } from './ui/button'

const WIDE = '(min-width: 768px)'
// Read by the script in index.html before the first paint.
const COLOR_VISION_KEY = 'imbi-color-vision'

// The shell of every signed-in page: the top bar or the sidebar (the
// user's `ui` preference), once, and the page beside it. The nav stays
// mounted while a lazy page chunk loads.
export function AppShell({ fallback }: { fallback: ReactNode }) {
  const { selectedOrganization } = useOrganization()
  const { pathname, search } = useLocation()
  useEffect(() => recordSearch(pathname, search), [pathname, search])
  const { isLoaded, prefs } = useUiPreferences()
  const wide = useSyncExternalStore(subscribeWide, isWide)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const menuRef = useRef<HTMLButtonElement>(null)
  const closeDrawer = () => {
    // Commit now: Menu is inert until the drawer closes, and an inert
    // button takes no focus.
    flushSync(() => setDrawerOpen(false))
    menuRef.current?.focus()
  }
  // Below md only: Cmd/Ctrl+K shows the drawer for its search box.
  const openDrawer = () => setDrawerOpen(!isWide())
  // Each increment starts the First Look tour again. A new organization
  // starts at 0, so its tour starts only on a new replay.
  const orgSlug = selectedOrganization?.slug
  const [replay, setReplay] = useState({ count: 0, orgSlug })
  if (replay.orgSlug !== orgSlug) setReplay({ count: 0, orgSlug })
  const onReplay = () => setReplay((r) => ({ ...r, count: r.count + 1 }))
  const side = prefs.nav === 'side'
  // The top bar has no drawer: close it when the sidebar goes.
  if (!side && drawerOpen) setDrawerOpen(false)
  // The open drawer is modal: the page behind it takes no focus.
  const behindDrawer = side && drawerOpen && !wide
  const settings = pathname.startsWith('/settings')
  // Settings always uses the full 248px slot.
  const rail = side && wide && prefs.rail && !settings

  // index.css sizes --app-top and --app-left from these attributes.
  useLayoutEffect(() => {
    const root = document.documentElement
    root.toggleAttribute('data-side-nav', side)
    root.toggleAttribute('data-rail', rail)
    return () => {
      root.removeAttribute('data-side-nav')
      root.removeAttribute('data-rail')
    }
  }, [side, rail])

  // Color vision (Settings › Appearance): index.css restyles the status
  // colors per value. The copy in this browser lets the script
  // in index.html set it before the first paint. Until the server value
  // is read, the attribute from index.html stays.
  useLayoutEffect(() => {
    if (!isLoaded) return
    const root = document.documentElement
    root.setAttribute('data-color-vision', prefs.color_vision)
    storage.setItem(COLOR_VISION_KEY, prefs.color_vision)
    return () => root.removeAttribute('data-color-vision')
  }, [isLoaded, prefs.color_vision])

  // "Back to Imbi" in Settings returns to the last page outside it.
  useEffect(() => {
    if (!settings) session.setItem(LAST_PAGE_KEY, pathname + search)
    setDrawerOpen(false)
  }, [pathname, search, settings])

  return (
    <ShortcutsProvider orgSlug={selectedOrganization?.slug ?? ''}>
      <div className="bg-tertiary text-primary min-h-screen">
        {side ? (
          <>
            <AppSidebar
              drawerOpen={drawerOpen && !wide}
              onCloseDrawer={closeDrawer}
              onOpenDrawer={openDrawer}
              onReplay={onReplay}
              rail={rail}
              settings={settings}
            />
            <MobileBar
              inert={behindDrawer}
              menuRef={menuRef}
              onMenu={() => setDrawerOpen(true)}
            />
            <CustomizeShortcuts />
          </>
        ) : (
          <>
            <Navigation onReplay={onReplay} />
            <ShortcutBar />
          </>
        )}
        {/* The fixed nav takes --app-top above and --app-left beside. */}
        <div className="pt-(--app-top) pl-(--app-left)" inert={behindDrawer}>
          <Suspense fallback={fallback}>
            <Outlet />
          </Suspense>
        </div>
      </div>
      <div inert={behindDrawer}>
        <AssistantPanel />
      </div>
      {selectedOrganization && (
        <FirstLook
          // A new organization has its own tour state.
          key={selectedOrganization.slug}
          orgSlug={selectedOrganization.slug}
          replay={replay.count}
        />
      )}
    </ShortcutsProvider>
  )
}

function isWide() {
  return window.matchMedia(WIDE).matches
}

/** Below the md breakpoint, the sidebar is a drawer behind this bar. */
function MobileBar({
  inert,
  menuRef,
  onMenu,
}: {
  inert: boolean
  menuRef: React.Ref<HTMLButtonElement>
  onMenu: () => void
}) {
  return (
    <div
      className="border-tertiary bg-primary fixed inset-x-0 top-0 z-30 flex h-14 items-center gap-2 border-b px-3 md:hidden"
      inert={inert}
    >
      <Button
        aria-label="Menu"
        className="text-secondary"
        onClick={onMenu}
        ref={menuRef}
        size="icon"
        variant="ghost"
      >
        <Menu className="size-5" />
      </Button>
      <Link className="text-primary font-extrabold" to="/dashboard">
        Imbi
      </Link>
    </div>
  )
}

function subscribeWide(onChange: () => void) {
  const mq = window.matchMedia(WIDE)
  mq.addEventListener('change', onChange)
  return () => mq.removeEventListener('change', onChange)
}
