import { Box, ExternalLink, Filter, LayoutGrid } from 'lucide-react'

import { pageForPath } from '@/lib/nav'
import type { Shortcut, ShortcutKind } from '@/lib/shortcuts'
import { cn } from '@/lib/utils'

const TONE: Record<ShortcutKind, string> = {
  link: 'bg-secondary text-secondary',
  page: 'bg-amber-bg text-amber-text',
  project: 'bg-info text-info',
  view: 'bg-success text-success',
}

/** The colored type tile of a shortcut; a page shows its zone icon. */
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
        : shortcut.kind === 'link'
          ? ExternalLink
          : (pageForPath(shortcut.href.split('?')[0])?.icon ?? LayoutGrid)
  return (
    <span
      aria-hidden
      className={cn(
        'flex size-5 shrink-0 items-center justify-center rounded-[5px]',
        TONE[shortcut.kind],
        className,
      )}
    >
      <Icon className="size-3.5" />
    </span>
  )
}
