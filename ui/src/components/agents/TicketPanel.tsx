import { type ReactNode, useState } from 'react'

import { ChevronRight } from 'lucide-react'

import { Card } from '@/components/ui/card'
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible'
import { cn } from '@/lib/utils'

/**
 * A card on the ticket Overview tab. A click on its header collapses
 * it; `actions` show only while it is open.
 */
export function TicketPanel({
  actions,
  children,
  clip = false,
  title,
}: {
  actions?: ReactNode
  children: ReactNode
  /** Clip wide content, such as Markdown. Do not set it on a panel with
   * a menu that opens past the card. */
  clip?: boolean
  title: string
}) {
  const [open, setOpen] = useState(true)
  return (
    <Collapsible asChild onOpenChange={setOpen} open={open}>
      <Card className={cn('group/panel p-0', clip && 'overflow-hidden')}>
        <div className="border-tertiary flex items-center group-data-[state=open]/panel:border-b">
          <h3 className="min-w-0 flex-1">
            <CollapsibleTrigger className="text-overline text-tertiary hover:text-primary focus-visible:ring-ring flex min-h-12 w-full items-center gap-2 px-5 py-3 text-left uppercase outline-none focus-visible:ring-2 focus-visible:ring-inset">
              <ChevronRight
                aria-hidden
                className="size-3.5 shrink-0 transition-transform group-data-[state=open]/panel:rotate-90"
              />
              {title}
            </CollapsibleTrigger>
          </h3>
          {open && actions && (
            <div className="flex shrink-0 items-center gap-1.5 py-2 pr-5">
              {actions}
            </div>
          )}
        </div>
        {/* Stays mounted, so that a collapse keeps an unsaved edit. */}
        <CollapsibleContent className="p-5" forceMount hidden={!open}>
          {children}
        </CollapsibleContent>
      </Card>
    </Collapsible>
  )
}
