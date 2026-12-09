import { type ReactNode, Suspense } from 'react'

import { Outlet } from 'react-router-dom'

import { Navigation } from '@/components/Navigation'
import { ShortcutBar } from '@/components/shortcuts/ShortcutBar'
import { ShortcutsProvider } from '@/components/shortcuts/ShortcutsContext'
import { useOrganization } from '@/contexts/OrganizationContext'

// The shell of every signed-in page: the top bar, once, and the page
// below it. The bar stays mounted while a lazy page chunk loads.
export function AppShell({ fallback }: { fallback: ReactNode }) {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  return (
    <ShortcutsProvider orgSlug={orgSlug}>
      <div className="bg-tertiary text-primary min-h-screen">
        <Navigation />
        <ShortcutBar />
        {/* The fixed top bar (and shortcut bar) is --app-top tall. */}
        <div className="pt-(--app-top)">
          <Suspense fallback={fallback}>
            <Outlet />
          </Suspense>
        </div>
      </div>
    </ShortcutsProvider>
  )
}
