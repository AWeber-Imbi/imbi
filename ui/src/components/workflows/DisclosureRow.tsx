import type { ReactNode } from 'react'

import { ChevronRight } from 'lucide-react'

import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible'

/** A setting that few steps need: its value on one line until it opens. */
export function DisclosureRow({
  children,
  label,
  summary,
}: {
  children: ReactNode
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
      <CollapsibleContent className="pb-4">{children}</CollapsibleContent>
    </Collapsible>
  )
}
