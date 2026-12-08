import { Link, useLocation } from 'react-router-dom'

import { ChevronDown } from 'lucide-react'

import { pageForPath, ZONES } from '@/lib/nav'

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from './ui/dropdown-menu'
import { useVisibleZones } from './ZoneNav'

/**
 * Zone › Page › entity, above the title of a page in a zone. The zone
 * button lists the other pages of the zone. A zone with no menu (Home,
 * Reports) shows only "Page › entity" for an entity (a report), else
 * nothing.
 */
export function Breadcrumb({ entity }: { entity?: string }) {
  const { pathname } = useLocation()
  const page = pageForPath(pathname)
  const zone = ZONES.find((z) => z.id === page?.zone)
  const siblings =
    useVisibleZones().find((v) => v.zone.id === zone?.id)?.pages ?? []
  if (!page) return null
  if (!zone?.menu)
    return entity ? (
      <nav
        aria-label="Breadcrumb"
        className="text-secondary mb-2 flex flex-wrap items-center gap-0.5 text-sm"
      >
        <Link className="text-info hover:text-primary" to={page.path}>
          {page.label}
        </Link>
        <span className="px-1">›</span>
        <span className="text-primary truncate">{entity}</span>
      </nav>
    ) : null
  return (
    <nav
      aria-label="Breadcrumb"
      className="text-secondary mb-2 flex flex-wrap items-center gap-0.5 text-sm"
    >
      <DropdownMenu modal={false}>
        <DropdownMenuTrigger className="text-info hover:bg-secondary -ml-1.5 inline-flex items-center gap-1 rounded-md px-1.5 py-0.5">
          {zone.label}
          <ChevronDown className="size-3" />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start" className="w-56">
          {siblings.map((p) => (
            <DropdownMenuItem asChild key={p.id}>
              <Link
                aria-current={p.id === page.id ? 'page' : undefined}
                className={p.id === page.id ? 'font-medium' : undefined}
                to={p.path}
              >
                {p.label}
              </Link>
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
      <span className="px-1">›</span>
      {entity ? (
        <>
          <Link className="hover:text-primary" to={page.path}>
            {page.label}
          </Link>
          <span className="px-1">›</span>
          <span className="text-primary truncate">{entity}</span>
        </>
      ) : (
        <span className="text-primary">{page.label}</span>
      )}
    </nav>
  )
}
