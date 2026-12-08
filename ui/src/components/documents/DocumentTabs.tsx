import { X } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { IconTooltip } from '@/components/ui/tooltip'

import type { DocumentTabsState } from './useDocumentTabs'

const INDEX = '__index'

/**
 * The strip of open documents, like editor tabs: the index first and
 * fixed, then one closable tab per open document. Not shown while no
 * document is open.
 */
export function DocumentTabs({
  activeId,
  close,
  ids,
  select,
  titles,
}: DocumentTabsState) {
  if (ids.length === 0) return null
  return (
    <Tabs
      onValueChange={(v) => select(v === INDEX ? null : v)}
      value={activeId && ids.includes(activeId) ? activeId : INDEX}
    >
      <TabsList className="mb-6 gap-4 overflow-x-auto">
        <TabsTrigger value={INDEX}>All documents</TabsTrigger>
        {ids.map((id) => {
          const title = titles.get(id) ?? 'Loading…'
          return (
            <div className="flex shrink-0 items-center gap-0.5" key={id}>
              <TabsTrigger
                className="max-w-56"
                onAuxClick={(e) => {
                  if (e.button === 1) close(id)
                }}
                value={id}
              >
                <span className="truncate">{title}</span>
              </TabsTrigger>
              <IconTooltip label="Close">
                <Button
                  aria-label={`Close ${title}`}
                  className="mb-1 size-5"
                  onClick={() => close(id)}
                  size="icon"
                  variant="ghost"
                >
                  <X className="size-3" />
                </Button>
              </IconTooltip>
            </div>
          )
        })}
      </TabsList>
    </Tabs>
  )
}
