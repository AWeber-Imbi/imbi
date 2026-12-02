import { useMemo } from 'react'

import { useQuery } from '@tanstack/react-query'

import {
  getProjectLogsHistogram,
  listProjectPlugins,
  searchProjectLogs,
} from '@/api/endpoints'
import { LogsExplorer } from '@/components/LogsExplorer'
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
      <div className="bg-primary rounded-lg border px-6 py-12 text-center">
        <div className="text-primary mb-2 text-sm font-medium">
          No logs plugin configured
        </div>
        <p className="text-tertiary text-xs">
          Assign a logs plugin to this project type or in project settings.
        </p>
      </div>
    )
  }

  return (
    <LogsExplorer
      environments={environments}
      fetchHistogram={(params, signal) =>
        getProjectLogsHistogram(orgSlug, projectId, params, signal)
      }
      fetchLogs={(params, signal) =>
        searchProjectLogs(orgSlug, projectId, params, signal)
      }
      queryKey={['project-logs', orgSlug, projectId]}
      sources={sources}
      storageKey={`imbi.logs.config.${projectId}`}
    />
  )
}
