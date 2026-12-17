import { useQuery } from '@tanstack/react-query'

import { getOperationsLogEntry } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import type { Agent, Environment, Project } from '@/types'

import { OperationsLogStreamRow } from './OperationsLogStreamRow'

interface Props {
  agentMap: Map<string, Agent>
  environmentsBySlug: Map<string, Environment>
  id: string
  onToggle: (id: string) => void
  orgSlug: string
  performerDisplayNames: Map<string, string>
  projectsBySlug: Map<string, Project>
  /** Set on the log of one project: an entry of another is not shown. */
  projectSlug?: string
}

/**
 * The entry of an `?entry=` link that is not in the feed: it is older, or
 * the filters or the grouping remove it. It is read by id, because the log
 * can be too long to load up to it.
 */
export function OperationsLogLinkedEntry({
  agentMap,
  environmentsBySlug,
  id,
  onToggle,
  orgSlug,
  performerDisplayNames,
  projectsBySlug,
  projectSlug,
}: Props) {
  const {
    data: entry,
    isError,
    refetch,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getOperationsLogEntry(orgSlug, id, signal),
    queryKey: ['operationsLog', 'entry', orgSlug, id],
    staleTime: 30_000,
  })
  if (isError && !entry)
    return (
      <div className="border-danger bg-danger/10 text-danger mb-3 rounded-md border px-3 py-2 text-sm">
        Failed to load the linked entry.{' '}
        <Button
          className="ml-2"
          onClick={() => void refetch()}
          size="sm"
          variant="ghost"
        >
          Retry
        </Button>
      </div>
    )
  if (!entry || (projectSlug && entry.project_slug !== projectSlug)) return null
  return (
    <section
      aria-label="Linked entry"
      className="border-tertiary bg-primary mb-3 overflow-hidden rounded-md border"
    >
      <OperationsLogStreamRow
        agentMap={agentMap}
        entry={entry}
        environment={environmentsBySlug.get(entry.environment_slug)}
        id={id}
        isOpen
        onToggle={onToggle}
        performerDisplayNames={performerDisplayNames}
        project={projectsBySlug.get(entry.project_slug)}
      />
    </section>
  )
}
