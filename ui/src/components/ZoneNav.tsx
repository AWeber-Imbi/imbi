import { Link, useLocation } from 'react-router-dom'

import { ChevronDown, Menu } from 'lucide-react'

import { useNavAccess } from '@/hooks/useNavAccess'
import {
  canSee,
  type NavPage,
  type NavZone,
  pageForPath,
  PAGES,
  SOON_PAGES,
  ZONES,
} from '@/lib/nav'
import { cn } from '@/lib/utils'

import { Badge } from './ui/badge'
import { Button } from './ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from './ui/dropdown-menu'

interface VisibleZone {
  pages: NavPage[]
  zone: NavZone
}

const ITEM_CLASS = 'h-auto gap-2 rounded-lg px-3 py-2 transition-colors'
const ACTIVE_CLASS =
  'bg-amber-bg text-amber-text hover:bg-amber-bg hover:text-amber-text'
const IDLE_CLASS = 'text-secondary hover:bg-secondary hover:text-primary'

export function PageItem({ page }: { page: NavPage }) {
  const Icon = page.icon
  return (
    <DropdownMenuItem asChild className="gap-3 py-2">
      <Link to={page.path}>
        <Icon className="text-tertiary size-4" />
        <span className="flex flex-col">
          <span className="text-sm font-medium">{page.label}</span>
          <span className="text-tertiary text-xs">{page.note}</span>
        </span>
      </Link>
    </DropdownMenuItem>
  )
}

/** The coming pages of a zone: disabled items with a Soon badge. */
export function SoonItems({ zone }: { zone: NavZone['id'] }) {
  return SOON_PAGES.filter((p) => p.zone === zone).map((page) => {
    const Icon = page.icon
    return (
      <DropdownMenuItem className="gap-3 py-2" disabled key={page.id}>
        <Icon className="text-tertiary size-4" />
        <span className="flex flex-col">
          <span className="text-sm font-medium">{page.label}</span>
          <span className="text-tertiary text-xs">{page.note}</span>
        </span>
        <Badge className="ml-auto" variant="neutral">
          Soon
        </Badge>
      </DropdownMenuItem>
    )
  })
}

/** The zones with at least one page that the current user can open. */
export function useVisibleZones(): VisibleZone[] {
  const access = useNavAccess()
  return ZONES.map((zone) => ({
    pages: PAGES.filter(
      (p) => p.zone === zone.id && canSee(p.gate, access),
    ).sort((a, b) => a.label.localeCompare(b.label)),
    zone,
  })).filter(({ pages }) => pages.length > 0)
}

/**
 * The zones of the top bar. A zone with a menu opens it on click; a zone
 * with one page is a link. Below the md breakpoint one Menu button lists
 * every zone.
 */
export function ZoneNav() {
  const zones = useVisibleZones()
  const { pathname } = useLocation()
  const activeZone = pageForPath(pathname)?.zone
  return (
    <>
      <div className="hidden items-center gap-1 md:flex" data-tour="zones">
        {/* The logo is the Home link on wide screens. */}
        {zones
          .filter(({ zone }) => zone.id !== 'home')
          .map(({ pages, zone }) => {
            const active = zone.id === activeZone
            const className = cn(ITEM_CLASS, active ? ACTIVE_CLASS : IDLE_CLASS)
            if (!zone.menu) {
              return (
                <Button
                  asChild
                  className={className}
                  data-tour={`zone-${zone.id}`}
                  key={zone.id}
                  variant="ghost"
                >
                  <Link
                    aria-current={active ? 'page' : undefined}
                    to={pages[0].path}
                  >
                    <span>{zone.label}</span>
                  </Link>
                </Button>
              )
            }
            return (
              <DropdownMenu key={zone.id} modal={false}>
                <DropdownMenuTrigger asChild>
                  <Button
                    aria-current={active ? 'true' : undefined}
                    className={className}
                    data-tour={`zone-${zone.id}`}
                    variant="ghost"
                  >
                    <span>{zone.label}</span>
                    <ChevronDown className="size-3" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" className="w-72">
                  {pages.map((page) => (
                    <PageItem key={page.id} page={page} />
                  ))}
                  <SoonItems zone={zone.id} />
                </DropdownMenuContent>
              </DropdownMenu>
            )
          })}
      </div>
      <div className="md:hidden">
        <DropdownMenu modal={false}>
          <DropdownMenuTrigger asChild>
            <Button
              aria-label="Menu"
              className="text-secondary hover:bg-secondary"
              size="icon"
              variant="ghost"
            >
              <Menu className="size-5" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start" className="w-72">
            {zones.map(({ pages, zone }, i) => (
              <div key={zone.id}>
                {i > 0 && <DropdownMenuSeparator />}
                <DropdownMenuLabel className="text-tertiary text-xs">
                  {zone.label}
                </DropdownMenuLabel>
                {pages.map((page) => (
                  <PageItem key={page.id} page={page} />
                ))}
                <SoonItems zone={zone.id} />
              </div>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </>
  )
}
