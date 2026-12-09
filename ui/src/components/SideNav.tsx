import type { ReactNode } from 'react'

import { Link } from 'react-router-dom'

import { cn } from '@/lib/utils'

/** The sticky sidebar of the Settings pages under the top bar. */
export function SideNav({ children }: { children: ReactNode }) {
  return (
    <aside className="border-tertiary bg-primary sticky top-(--app-top) h-[calc(100vh-var(--app-top))] w-64 shrink-0 overflow-y-auto border-r px-3 py-4">
      {children}
    </aside>
  )
}

/** A group title of the {@link SideNav}. */
export function SideNavHeading({ children }: { children: ReactNode }) {
  return (
    <h2 className="text-tertiary px-2 pt-2 pb-1 text-[11px] font-semibold tracking-wider uppercase">
      {children}
    </h2>
  )
}

/** A link of the {@link SideNav}; `current` marks the open page. */
export function SideNavLink({
  children,
  current,
  to,
}: {
  children: ReactNode
  current: boolean
  to: string
}) {
  return (
    <Link
      aria-current={current ? 'page' : undefined}
      className={cn(
        'block rounded-md px-2 py-1.5 text-sm',
        current
          ? 'bg-amber-bg font-medium text-amber-text'
          : 'text-secondary hover:bg-secondary hover:text-primary',
      )}
      to={to}
    >
      {children}
    </Link>
  )
}
