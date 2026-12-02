import { useState } from 'react'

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
import { agentsPath } from '@/components/agents/agentsNav'
import { Alert } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { ErrorBanner } from '@/components/ui/error-banner'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { formatRelativeDate } from '@/lib/formatDate'
import { queryKeys } from '@/lib/queryKeys'

import { AddSourceDialog } from './AddSourceDialog'
import { shortSha } from './shortSha'
import { SourcedSwarm } from './SourcedSwarm'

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
    <li className="px-5 py-2.5">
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
    </li>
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
      <div className="p-8">
        <ErrorBanner error={source.error} title="Failed to load the source" />
      </div>
    )
  }
  const s = source.data
  if (!s) return <div className="text-tertiary p-8">Loading…</div>
  return (
    <div className="flex flex-col gap-4 p-8">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <Link
            className="text-tertiary text-xs hover:underline"
            to={agentsPath('swarm-sources')}
          >
            Swarm sources
          </Link>
          <h1 className="text-lg font-medium">{s.name}</h1>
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
          <ul className="divide-tertiary divide-y">
            {s.directories.map((d) => (
              <DirectoryRow directory={d} key={d.path} sourceSlug={slug} />
            ))}
          </ul>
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

function SourceList({ orgSlug }: { orgSlug: string }) {
  const canWrite = useHasPermission('swarm_source:write', orgSlug)
  const [adding, setAdding] = useState(false)
  const sources = useQuery({
    queryFn: ({ signal }) => listSwarmSources(orgSlug, signal),
    queryKey: queryKeys.swarmSources(orgSlug),
  })
  const rows = sources.data ?? []

  return (
    <div className="flex flex-col gap-4 p-8">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-lg font-medium">Swarm sources</h1>
          <p className="text-tertiary text-sm">
            Git repositories that hold swarm directories. Each directory with a
            workflow.toml is one read-only swarm.
          </p>
        </div>
        {canWrite && (
          <Button onClick={() => setAdding(true)}>Add source</Button>
        )}
      </div>
      {sources.error && (
        <ErrorBanner error={sources.error} title="Failed to load sources" />
      )}
      <Card className="overflow-hidden p-0">
        {rows.length === 0 ? (
          <p className="text-tertiary px-5 py-6 text-center text-sm">
            {sources.isLoading
              ? 'Loading…'
              : 'No sources. Add a source to sync swarms from a git repository.'}
          </p>
        ) : (
          <table className="w-full text-sm">
            <thead className="border-tertiary text-tertiary border-b text-left text-xs">
              <tr>
                {['Name', 'Repository', 'Ref', 'Path', 'Synced', 'SHA'].map(
                  (h) => (
                    <th className="px-4 py-2 font-normal" key={h}>
                      {h}
                    </th>
                  ),
                )}
                <th className="px-4 py-2 text-right font-normal">Swarms</th>
                <th className="px-4 py-2 font-normal">State</th>
              </tr>
            </thead>
            <tbody className="divide-tertiary divide-y">
              {rows.map((s) => (
                <tr key={s.slug}>
                  <td className="px-4 py-2">
                    <Link
                      className="font-medium hover:underline"
                      to={agentsPath('swarm-sources', s.slug)}
                    >
                      {s.name}
                    </Link>
                  </td>
                  <td className="text-secondary max-w-xs truncate px-4 py-2 font-mono text-xs">
                    {s.repository_url}
                  </td>
                  <td className="text-secondary px-4 py-2 font-mono text-xs">
                    {s.ref ?? 'default'}
                  </td>
                  <td className="text-secondary px-4 py-2 font-mono text-xs">
                    {s.path || '/'}
                  </td>
                  <td className="text-tertiary px-4 py-2 text-xs whitespace-nowrap">
                    {s.synced_at ? formatRelativeDate(s.synced_at) : 'never'}
                  </td>
                  <td className="text-tertiary px-4 py-2 font-mono text-xs">
                    {shortSha(s.head_sha)}
                  </td>
                  <td className="px-4 py-2 text-right">{s.swarm_count}</td>
                  <td className="px-4 py-2">
                    <SyncState source={s} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
      {adding && (
        <AddSourceDialog onClose={() => setAdding(false)} orgSlug={orgSlug} />
      )}
    </div>
  )
}

function SyncState({ source }: { source: SwarmSource }) {
  if (source.sync_error) {
    return (
      <Badge title={source.sync_error} variant="danger">
        sync failed
      </Badge>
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
