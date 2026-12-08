import { Box, Filter, LayoutGrid } from 'lucide-react'

import { pageForPath } from '@/lib/nav'
import type { Shortcut, ShortcutKind } from '@/lib/shortcuts'
import { cn } from '@/lib/utils'

const TONE: Record<ShortcutKind, string> = {
  page: 'text-amber-text',
  project: 'text-info',
  view: 'text-success',
}

/** The colored type icon of a shortcut; a page shows its zone icon. */
export function ShortcutTile({
  className,
  shortcut,
}: {
  className?: string
  shortcut: Pick<Shortcut, 'href' | 'kind'>
}) {
  const Icon =
    shortcut.kind === 'project'
      ? Box
      : shortcut.kind === 'view'
        ? Filter
        : (pageForPath(shortcut.href.split('?')[0])?.icon ?? LayoutGrid)
  return (
    <span
      aria-hidden
      className={cn(
        'flex size-5 shrink-0 items-center justify-center',
        TONE[shortcut.kind],
        className,
      )}
    >
      <Icon className="size-4" />
    </span>
  )
}
