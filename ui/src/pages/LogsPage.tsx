import { useMemo } from 'react'

import { getOrgLogsHistogram, searchOrgLogs } from '@/api/endpoints'
import { LogsExplorer, LogsUnavailable } from '@/components/LogsExplorer'
import { Navigation } from '@/components/Navigation'
import { Button } from '@/components/ui/button'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useEnvironments, useLogSources } from '@/hooks/useOrgResources'
import { usePageTitle } from '@/hooks/usePageTitle'

/** Log search for the whole organization, with no project. */
export function LogsPage() {
  usePageTitle('Logs')
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const canRead = useHasPermission('logs:read', orgSlug)
  const { data: logSources, isError } = useLogSources(orgSlug, {
    enabled: canRead,
  })
  // Wait for the environments: the explorer picks the default
  // environments from them, and a search before that searches all.
  const {
    data: environments,
    isError: envsError,
    refetch: refetchEnvs,
  } = useEnvironments(orgSlug, {
    enabled: canRead,
  })
  const sources = useMemo(
    () =>
      (logSources ?? []).map((s) => ({
        defaultEnvironments: s.default_environments,
        id: s.slug,
        label: s.name,
        queryHelp: s.query_help,
        supportsHistogram: s.supports_histogram,
      })),
    [logSources],
  )

  const unavailable = !canRead || isError || logSources?.length === 0
  return (
    <div className="bg-tertiary text-primary min-h-screen">
      <Navigation currentView="logs" />
      <main className="px-6 pt-20 pb-12">
        {unavailable ? (
          <LogsUnavailable
            body="It needs the logs:read permission and a logs Integration that supports search with no project."
            title="Log search is not available"
          />
        ) : envsError && !environments ? (
          <div className="bg-primary rounded-lg border px-6 py-12 text-center">
            <div className="text-primary mb-2 text-sm font-medium">
              Could not load the environments
            </div>
            <Button
              onClick={() => void refetchEnvs()}
              size="sm"
              variant="outline"
            >
              Try again
            </Button>
          </div>
        ) : (
          logSources &&
          environments && (
            <LogsExplorer
              environments={environments}
              envsAtMount
              fetchHistogram={(params, signal) =>
                getOrgLogsHistogram(orgSlug, params, signal)
              }
              fetchLogs={(params, signal) =>
                searchOrgLogs(orgSlug, params, signal)
              }
              key={orgSlug}
              queryKey={['org-logs', orgSlug]}
              showQuery
              showService
              sources={sources}
              storageKey={`imbi.logs.config.org.${orgSlug}`}
            />
          )
        )}
      </main>
    </div>
  )
}
