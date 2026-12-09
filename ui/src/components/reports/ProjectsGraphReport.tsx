import { useMemo } from 'react'

import { useQuery } from '@tanstack/react-query'

import { getProjectsGraph } from '@/api/endpoints'
import { LazyProjectsGraphCanvas } from '@/components/LazyProjectsGraphCanvas'
import { Sk } from '@/components/ui/skeleton'
import { useOrganization } from '@/contexts/OrganizationContext'
import { EDGE_COLOR_DEPENDS_ON, type GraphEdge } from '@/lib/relationship-edges'

const CANVAS_HEIGHT = 'calc(100vh - 280px)'

// fallow-ignore-next-line complexity
export function ProjectsGraphReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''

  const { data, error, isLoading } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getProjectsGraph(orgSlug, signal),
    queryKey: ['projects-graph', orgSlug],
  })

  const edges = useMemo<GraphEdge[]>(
    () =>
      (data?.edges ?? []).map(({ source, target }) => ({
        arrowPlacement: 'end',
        fill: EDGE_COLOR_DEPENDS_ON,
        id: `${source}->${target}`,
        label: 'depends on',
        source,
        target,
      })),
    [data],
  )

  if (error) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="text-danger text-sm">
          Failed to load the project graph:{' '}
          {error instanceof Error ? error.message : 'Unknown error'}
        </div>
      </div>
    )
  }

  if (isLoading) {
    return (
      <div style={{ height: CANVAS_HEIGHT }}>
        <Sk h="100%" r={8} w="100%" />
      </div>
    )
  }

  return (
    <div style={{ height: CANVAS_HEIGHT }}>
      <LazyProjectsGraphCanvas edges={edges} projects={data?.nodes ?? []} />
    </div>
  )
}
