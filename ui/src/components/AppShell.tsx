import { type ReactNode, Suspense } from 'react'

import { Outlet } from 'react-router-dom'

import { Navigation } from '@/components/Navigation'

// The shell of every signed-in page: the top bar, once, and the page
// below it. The bar stays mounted while a lazy page chunk loads.
export function AppShell({ fallback }: { fallback: ReactNode }) {
  return (
    <div className="bg-tertiary text-primary min-h-screen">
      <Navigation />
      <Suspense fallback={fallback}>
        <Outlet />
      </Suspense>
    </div>
  )
}
