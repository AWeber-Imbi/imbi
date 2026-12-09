import { type ReactNode, useState } from 'react'

import { Link, useNavigate, useParams } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { RefreshCw, Trash2 } from 'lucide-react'
import { toast } from 'sonner'

import {
  deleteSwarmSource,
  getSwarmSource,
  listSwarmSources,
  type SourceDirectory,
  type SwarmSource,
  syncSwarmSource,
} from '@/api/swarmSources'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { agentsPath } from '@/components/agents/agentsNav'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Alert } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Sk } from '@/components/ui/skeleton'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { formatRelativeDate } from '@/lib/formatDate'
import { queryKeys } from '@/lib/queryKeys'

import { AddSourceDialog } from './AddSourceDialog'
import { shortSha } from './shortSha'
import { SourcedSwarm } from './SourcedSwarm'

const SOURCE_SORT = {
  name: (s: SwarmSource) => s.name,
  repository: (s: SwarmSource) => s.repository_url,
  state: (s: SwarmSource) => syncLabel(s),
  swarms: (s: SwarmSource) => s.swarm_count,
  synced: (s: SwarmSource) => (s.synced_at ? Date.parse(s.synced_at) : null),
}

type SourceSortKey = keyof typeof SOURCE_SORT

const SOURCE_COLUMNS: [string, string][] = [
  ['repository', 'Repository'],
  ['ref', 'Ref'],
  ['path', 'Path'],
  ['synced', 'Synced'],
  ['sha', 'SHA'],
  ['swarms', 'Swarms'],
  ['state', 'State'],
]

const onError = (err: unknown) => toast.error(extractApiErrorDetail(err))

/**
 * Agents > Swarm Sources (ADR 0029, Sources). The URL picks the view:
 * `/agents/swarm-sources` (list), `/agents/swarm-sources/<slug>`
 * (one source), and `/agents/swarm-sources/<slug>/swarms/<swarm>` (a
 * sourced swarm with its versions).
 */
export function SwarmSourcesPage() {
  const { action, slug, tab } = useParams<{
    action?: string
    slug?: string
    tab?: string
  }>()
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const canRead = useHasPermission('swarm:read', orgSlug)

  if (!orgSlug) {
    return (
      <div className="text-tertiary p-8 text-center">
        Select an organization to see its swarm sources.
      </div>
    )
  }
  if (!canRead) {
    return (
      <div className="text-tertiary p-8 text-center">
        You need the swarm:read permission to see swarm sources.
      </div>
    )
  }
  if (slug && action === 'swarms' && tab) {
    return (
      <SourcedSwarm
        key={`${slug}/${tab}`}
        orgSlug={orgSlug}
        slug={tab}
        sourceSlug={slug}
      />
    )
  }
  if (slug) return <SourceDetail key={slug} orgSlug={orgSlug} slug={slug} />
  return <SourceList orgSlug={orgSlug} />
}

function DirectoryRow({
  directory,
  sourceSlug,
}: {
  directory: SourceDirectory
  sourceSlug: string
}) {
  const saved = directory.version != null
  return (
    <div className="px-5 py-2.5" role="listitem">
      <div className="flex items-center gap-3">
        <span className="font-mono text-xs">{directory.path}</span>
        {saved ? (
          <Link
            className="text-sm font-medium hover:underline"
            to={agentsPath(
              'swarm-sources',
              sourceSlug,
              'swarms',
              directory.slug,
            )}
          >
            {directory.slug}
          </Link>
        ) : (
          <span className="text-secondary text-sm">{directory.slug}</span>
        )}
        <span className="flex-1" />
        {directory.errors.length ? (
          <Badge variant="warning">not valid</Badge>
        ) : (
          directory.version != null && (
            <span className="text-tertiary text-xs">
              {directory.result === 'new' ? 'new version' : 'version'}{' '}
              {directory.version}
            </span>
          )
        )}
      </div>
      {directory.errors.map((error) => (
        <p className="text-danger mt-1 font-mono text-xs" key={error}>
          {error}
        </p>
      ))}
    </div>
  )
}

function SourceDetail({ orgSlug, slug }: { orgSlug: string; slug: string }) {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const canWrite = useHasPermission('swarm_source:write', orgSlug)
  const [removing, setRemoving] = useState(false)
  const source = useQuery({
    queryFn: ({ signal }) => getSwarmSource(orgSlug, slug, signal),
    queryKey: queryKeys.swarmSources(orgSlug, slug),
  })
  const sync = useMutation({
    mutationFn: () => syncSwarmSource(orgSlug, slug),
    onError,
    onSuccess: (row) => {
      queryClient.setQueryData(queryKeys.swarmSources(orgSlug, slug), row)
      void queryClient.invalidateQueries({
        exact: true,
        queryKey: queryKeys.swarmSources(orgSlug),
      })
      void queryClient.invalidateQueries({
        queryKey: queryKeys.swarms(orgSlug),
      })
      if (row.sync_error) toast.error(`The sync failed: ${row.sync_error}`)
      else toast.success(`Synced at ${shortSha(row.head_sha)}`)
    },
  })
  const remove = useMutation({
    mutationFn: () => deleteSwarmSource(orgSlug, slug),
    onError,
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.swarmSources(orgSlug),
      })
      navigate(agentsPath('swarm-sources'))
    },
  })

  if (source.error) {
    return (
      <ErrorBanner error={source.error} title="Failed to load the source" />
    )
  }
  const s = source.data
  if (!s) return <SourceDetailSkeleton />
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <h2 className="text-lg font-medium">{s.name}</h2>
          <p className="text-secondary font-mono text-xs">
            {s.repository_url} · {s.ref ?? 'default branch'} · {s.path || '/'}
          </p>
          <p className="text-tertiary text-xs">
            {s.synced_at
              ? `Synced ${formatRelativeDate(s.synced_at)} at ${shortSha(s.head_sha)}`
              : 'Not synced'}
            {s.owner_team && ` · Owner team ${s.owner_team.name}`}
          </p>
        </div>
        {canWrite && (
          <>
            <Button
              disabled={sync.isPending}
              onClick={() => sync.mutate()}
              variant="outline"
            >
              <RefreshCw className="size-3.5" />
              {sync.isPending ? 'Syncing…' : 'Sync now'}
            </Button>
            <Button onClick={() => setRemoving(true)} variant="outline">
              <Trash2 className="size-3.5" />
              Remove
            </Button>
          </>
        )}
      </div>
      {s.sync_error && (
        <Alert title="The last sync failed" variant="danger">
          {s.sync_error}
          <div className="mt-1 text-xs">
            {s.head_sha
              ? `The last good commit, ${shortSha(s.head_sha)}, stays in use.`
              : 'No sync has read the repository. Make sure that the GitHub integration of the organization can read it, or that it is public.'}
          </div>
        </Alert>
      )}
      <Card className="overflow-hidden p-0">
        <div className="border-tertiary border-b px-5 py-3 text-sm font-medium">
          Directories at {shortSha(s.head_sha)}
        </div>
        {s.directories.length === 0 ? (
          <p className="text-tertiary px-5 py-4 text-sm">
            No directory with a workflow.toml.
          </p>
        ) : (
          <div className="divide-tertiary divide-y" role="list">
            {s.directories.map((d) => (
              <DirectoryRow directory={d} key={d.path} sourceSlug={slug} />
            ))}
          </div>
        )}
      </Card>
      <ConfirmDialog
        confirmLabel="Remove"
        description={
          s.swarms.length
            ? `These swarms stay, read-only, and their versions still run from git: ${s.swarms.map((w) => w.slug).join(', ')}.`
            : 'The source has no swarms.'
        }
        onCancel={() => setRemoving(false)}
        onConfirm={() => {
          setRemoving(false)
          remove.mutate()
        }}
        open={removing}
        title={`Remove the source ${s.name}?`}
      />
    </div>
  )
}

/** A source while it loads: title lines and the directory card. */
function SourceDetailSkeleton() {
  return (
    <div aria-busy className="flex flex-col gap-4">
      <div className="flex flex-col gap-1.5">
        <Sk h={20} w={200} />
        <Sk h={11} w={320} />
        <Sk h={11} w={220} />
      </div>
      <Card className="overflow-hidden p-0">
        <div className="border-tertiary border-b px-5 py-3">
          <Sk h={14} w={160} />
        </div>
        {[0, 1, 2].map((i) => (
          <div className="flex gap-3 px-5 py-3" key={i}>
            <Sk h={12} w={140} />
            <Sk h={12} w={100} />
          </div>
        ))}
      </Card>
    </div>
  )
}

function SourceList({ orgSlug }: { orgSlug: string }) {
  const canWrite = useHasPermission('swarm_source:write', orgSlug)
  const [adding, setAdding] = useState(false)
  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('settings-swarm-sources')
  const sources = useQuery({
    queryFn: ({ signal }) => listSwarmSources(orgSlug, signal),
    queryKey: queryKeys.swarmSources(orgSlug),
  })
  const rows = sources.data ?? []
  const { facet, matches } = useTableFacets(
    ['state'] as const,
    (s: SwarmSource) => [syncLabel(s)],
    rows,
  )
  const q = search.trim().toLowerCase()
  const shown = rows.filter(
    (s) =>
      matches(s) &&
      `${s.name} ${s.slug} ${s.repository_url}`.toLowerCase().includes(q),
  )
  const sort = useSort(shown, SOURCE_SORT)
  const header = (key: SourceSortKey, label: string, control?: ReactNode) => ({
    ariaSort: sort.ariaSort(key),
    header: headerWithFilter(
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>,
      control,
    ),
    key,
  })

  return (
    <div className="flex flex-col gap-4">
      <p className="text-tertiary text-sm">
        Git repositories that hold swarm directories. Each directory with a
        workflow.toml is one read-only swarm.
      </p>
      <AdminSection
        error={sources.error}
        errorTitle="Failed to load sources"
        headerActions={
          <ColumnPicker
            columns={SOURCE_COLUMNS}
            hidden={hidden}
            onChange={setHidden}
          />
        }
        onSearchChange={setSearch}
        search={search}
        searchPlaceholder="Search sources..."
      >
        <SettingsCreateButton
          label="New source"
          onClick={canWrite ? () => setAdding(true) : undefined}
        />
        <AdminTable
          columns={(
            [
              {
                ...header('name', 'Name'),
                render: (s) => <span className="font-medium">{s.name}</span>,
              },
              {
                ...header('repository', 'Repository'),
                render: (s) => (
                  <span className="text-secondary block max-w-xs truncate font-mono text-xs">
                    {s.repository_url}
                  </span>
                ),
              },
              {
                header: 'Ref',
                key: 'ref',
                render: (s) => (
                  <span className="text-secondary font-mono text-xs">
                    {s.ref ?? 'default'}
                  </span>
                ),
              },
              {
                header: 'Path',
                key: 'path',
                render: (s) => (
                  <span className="text-secondary font-mono text-xs">
                    {s.path || '/'}
                  </span>
                ),
              },
              {
                ...header('synced', 'Synced'),
                render: (s) => (
                  <span className="text-tertiary text-xs whitespace-nowrap">
                    {s.synced_at ? formatRelativeDate(s.synced_at) : 'never'}
                  </span>
                ),
              },
              {
                header: 'SHA',
                key: 'sha',
                render: (s) => (
                  <span className="text-tertiary font-mono text-xs">
                    {shortSha(s.head_sha)}
                  </span>
                ),
              },
              {
                ...header('swarms', 'Swarms'),
                cellAlign: 'right',
                headerAlign: 'right',
                render: (s) => s.swarm_count,
              },
              {
                ...header(
                  'state',
                  'State',
                  facet('state', 'State', (v) => v),
                ),
                // Above the row link, so the sync error tooltip gets hover.
                interactive: true,
                render: (s) => <SyncState source={s} />,
              },
            ] satisfies AdminTableColumn<SwarmSource>[]
          ).filter((c) => !hidden.includes(c.key))}
          emptyMessage={
            rows.length
              ? 'No sources match.'
              : 'No sources. Add a source to sync swarms from a git repository.'
          }
          getRowHref={(s) => agentsPath('swarm-sources', s.slug)}
          getRowKey={(s) => s.slug}
          getRowLabel={(s) => s.name}
          loading={sources.isLoading}
          rows={sort.sorted}
        />
      </AdminSection>
      {adding && (
        <AddSourceDialog onClose={() => setAdding(false)} orgSlug={orgSlug} />
      )}
    </div>
  )
}

/** The State badge's words, for the facet and the sort. */
function syncLabel(source: SwarmSource): string {
  if (source.sync_error) return 'sync failed'
  if (!source.synced_at) return 'not synced'
  const invalid = source.directories.filter((d) => d.errors.length).length
  return invalid ? 'not valid' : 'synced'
}

function SyncState({ source }: { source: SwarmSource }) {
  if (source.sync_error) {
    return (
      <IconTooltip label={source.sync_error}>
        <Badge variant="danger">sync failed</Badge>
      </IconTooltip>
    )
  }
  if (!source.synced_at) return <Badge variant="neutral">not synced</Badge>
  const invalid = source.directories.filter((d) => d.errors.length).length
  return invalid ? (
    <Badge variant="warning">{invalid} not valid</Badge>
  ) : (
    <Badge variant="success">synced</Badge>
  )
}
