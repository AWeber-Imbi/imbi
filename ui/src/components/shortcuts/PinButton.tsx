import { useLocation } from 'react-router-dom'

import { Pin, PinOff } from 'lucide-react'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { MAX_SHORTCUTS } from '@/lib/shortcuts'

import { useShortcuts } from './ShortcutsContext'

/**
 * Pins the current location to the shortcut bar, or unpins it. A URL
 * with a query (a list with filters) pins as a saved view.
 */
export function PinButton({
  kind = 'page',
  label,
}: {
  /** What the location is without a query: a page or a project. */
  kind?: 'page' | 'project'
  label: string | undefined
}) {
  const shortcuts = useShortcuts()
  const { pathname, search } = useLocation()
  if (!shortcuts || !label) return null
  const href = pathname + search
  const pinned = shortcuts.pinnedHref(href)
  const full = shortcuts.prefs.items.length >= MAX_SHORTCUTS
  const toggle = () => {
    if (pinned) {
      shortcuts.unpin(pinned.id)
      toast.success(`Unpinned ${pinned.label}`, {
        action: {
          label: 'Undo',
          onClick: () =>
            shortcuts.pin({
              href: pinned.href,
              kind: pinned.kind,
              label: pinned.label,
            }),
        },
      })
      return
    }
    shortcuts.pin({ href, kind: search ? 'view' : kind, label })
    toast.success(`Pinned ${label} to your shortcuts`, {
      action: {
        label: 'Undo',
        // The new shortcut has the href; unpin by it, not by a stale id.
        onClick: () => shortcuts.unpinHref(href),
      },
      cancel: { label: 'Customize', onClick: () => shortcuts.customize(true) },
    })
  }
  return (
    <Button
      aria-pressed={!!pinned}
      disabled={!pinned && full}
      onClick={toggle}
      size="sm"
      variant="outline"
    >
      {pinned ? <PinOff /> : <Pin />}
      {pinned ? 'Pinned' : search ? 'Pin this view' : 'Pin'}
    </Button>
  )
}
