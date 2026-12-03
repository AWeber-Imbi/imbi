import { useMemo } from 'react'

import { useQuery } from '@tanstack/react-query'

import {
  getProjectLogsHistogram,
  listProjectPlugins,
  searchProjectLogs,
} from '@/api/endpoints'
import { LogsExplorer, LogsUnavailable } from '@/components/LogsExplorer'
import type { Environment } from '@/types'

interface LogsTabProps {
  environments?: Environment[]
  orgSlug: string
  projectId: string
}

export function LogsTab({
  environments = [],
  orgSlug,
  projectId,
}: LogsTabProps) {
  const { data: assignments } = useQuery({
    queryFn: ({ signal }) => listProjectPlugins(orgSlug, projectId, signal),
    queryKey: ['project-plugins', orgSlug, projectId],
    staleTime: 5 * 60_000,
  })

  const sources = useMemo(
    () =>
      (assignments ?? [])
        .filter((a) => a.plugin_type === 'logs')
        .map((a) => {
          const raw = a.options['default_environments']
          return {
            defaultEnvironments:
              typeof raw === 'string'
                ? raw
                    .split(',')
                    .map((s) => s.trim())
                    .filter(Boolean)
                : [],
            id: a.plugin_id,
            label: a.label,
            supportsHistogram: a.supports_histogram,
          }
        }),
    [assignments],
  )

  if (sources.length === 0 && assignments !== undefined) {
    return (
      <LogsUnavailable
        body="Assign a logs plugin to this project type or in project settings."
        title="No logs plugin configured"
      />
    )
  }

  // A new key on a project change resets the explorer state, so the
  // environment selection of the previous project does not stay.
  return (
    <LogsExplorer
      environments={environments}
      fetchHistogram={(params, signal) =>
        getProjectLogsHistogram(orgSlug, projectId, params, signal)
      }
      fetchLogs={(params, signal) =>
        searchProjectLogs(orgSlug, projectId, params, signal)
      }
      key={projectId}
      queryKey={['project-logs', orgSlug, projectId]}
      sources={sources}
      storageKey={`imbi.logs.config.${projectId}`}
    />
  )
}
