import { Rss, Table, X } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { IconTooltip } from '@/components/ui/tooltip'

import type { DocumentTabsState } from './useDocumentTabs'

export type ListTab = 'feed' | 'index'

/**
 * The one tab bar of the Documents page, like editor tabs: Activity
 * feed and Index first and fixed, then one closable tab per open
 * document.
 */
export function DocumentTabs({
  activeId,
  close,
  ids,
  indexCount,
  listTab,
  onListTab,
  select,
  titles,
}: DocumentTabsState & {
  indexCount: number
  listTab: ListTab
  onListTab: (tab: ListTab) => void
}) {
  return (
    <Tabs
      onValueChange={(v) => {
        if (v === 'feed' || v === 'index') {
          onListTab(v)
          if (activeId) select(null)
        } else {
          select(v)
        }
      }}
      value={activeId && ids.includes(activeId) ? activeId : listTab}
    >
      <TabsList className="mb-6 overflow-x-auto">
        <TabsTrigger className="gap-1.5" value="feed">
          <Rss className="size-3.5" />
          Activity feed
        </TabsTrigger>
        <TabsTrigger className="gap-1.5" value="index">
          <Table className="size-3.5" />
          Index ({indexCount})
        </TabsTrigger>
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
