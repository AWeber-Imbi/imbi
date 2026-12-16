import type { ReactNode } from 'react'

import { ChevronRight } from 'lucide-react'

import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible'

/** A setting that few steps need: its value on one line until it
 * opens. `disabled` disables the content; the row still opens. */
export function DisclosureRow({
  children,
  disabled,
  label,
  summary,
}: {
  children: ReactNode
  disabled?: boolean
  label: string
  summary: string
}) {
  return (
    <Collapsible className="border-tertiary border-t">
      <CollapsibleTrigger className="group flex w-full items-center gap-2 py-3 text-left text-sm">
        {label}
        <span className="text-chip text-tertiary ml-auto min-w-0 truncate">
          {summary}
        </span>
        <ChevronRight className="text-secondary size-4 shrink-0 transition-transform group-data-[state=open]:rotate-90" />
      </CollapsibleTrigger>
      <CollapsibleContent className="pb-4">
        <fieldset className="min-w-0" disabled={disabled}>
          {children}
        </fieldset>
      </CollapsibleContent>
    </Collapsible>
  )
}
