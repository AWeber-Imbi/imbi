import { useState } from 'react'

import { Link } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ExternalLink } from 'lucide-react'
import { toast } from 'sonner'

import { activateSwarm } from '@/api/endpoints'
import { duplicateSwarm, getSwarmVersionDiff } from '@/api/swarmSources'
import { agentsPath } from '@/components/agents/agentsNav'
import { useSwarm, useSwarmVersions } from '@/components/swarms/swarmQueries'
import type { SwarmVersion } from '@/components/swarms/types'
import { Alert } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import { Sk } from '@/components/ui/skeleton'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { formatRelativeDate } from '@/lib/formatDate'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'

import { shortSha } from './shortSha'

const onError = (err: unknown) => toast.error(extractApiErrorDetail(err))

const STATE_BADGE = {
  active: 'success',
  draft: 'warning',
  retired: 'neutral',
} as const

/**
 * A sourced swarm (design 7): read-only, with its versions. "Review"
 * on a draft opens the diff against the active version.
 */
export function SourcedSwarm({
  orgSlug,
  slug,
  sourceSlug,
}: {
  orgSlug: string
  slug: string
  sourceSlug: string
}) {
  const canWrite = useHasPermission('swarm:write', orgSlug)
  const [reviewing, setReviewing] = useState<null | SwarmVersion>(null)
  const [duplicating, setDuplicating] = useState(false)
  const swarm = useSwarm(orgSlug, slug)
  const versions = useSwarmVersions(orgSlug, slug)

  const error = swarm.error ?? versions.error
  if (error) {
    return <ErrorBanner error={error} title="Failed to load the swarm" />
  }
  if (!swarm.data || !versions.data) {
    return (
      <div aria-busy className="flex flex-col gap-4">
        <div className="flex flex-col gap-1.5">
          <Sk h={11} w={90} />
          <Sk h={20} w={220} />
          <Sk h={13} w={360} />
        </div>
        <Card className="overflow-hidden p-0">
          <div className="border-tertiary border-b px-5 py-3">
            <Sk h={14} w={80} />
          </div>
          {[0, 1, 2].map((i) => (
            <div className="flex gap-3 px-5 py-3" key={i}>
              <Sk h={13} w={30} />
              <Sk h={18} r={9999} w={56} />
              <Sk h={12} w={180} />
            </div>
          ))}
        </Card>
      </div>
    )
  }
  const rows = versions.data
  const shown =
    rows.find((v) => v.version === swarm.data.active_version) ?? rows[0]
  const url = shown?.source_url
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <Link
            className="text-tertiary text-xs hover:underline"
            to={agentsPath('swarm-sources', sourceSlug)}
          >
            {sourceSlug}
          </Link>
          <h2 className="text-lg font-medium">{swarm.data.name}</h2>
          {swarm.data.description && (
            <p className="text-secondary text-sm">{swarm.data.description}</p>
          )}
        </div>
        {canWrite && (
          <Button onClick={() => setDuplicating(true)} variant="outline">
            Duplicate as editable
          </Button>
        )}
      </div>
      {shown?.source_commit_sha && (
        <Alert icon={null} variant="info">
          <div className="flex items-center gap-2">
            <span className="flex-1">
              Synced from <span className="font-mono">{url ?? 'git'}</span> at{' '}
              <span className="font-mono">
                {shortSha(shown.source_commit_sha)}
              </span>
              , <span className="font-mono">{shown.source_path}</span>.
              Read-only.
            </span>
            {url && (
              <a
                className="inline-flex items-center gap-1 text-xs hover:underline"
                href={treeUrl(
                  url,
                  shown.source_commit_sha,
                  shown.source_path ?? '',
                )}
                rel="noreferrer"
                target="_blank"
              >
                View in GitHub <ExternalLink className="size-3" />
              </a>
            )}
          </div>
        </Alert>
      )}
      <Card className="overflow-hidden p-0">
        <div className="border-tertiary border-b px-5 py-3 text-sm font-medium">
          Versions
        </div>
        <div className="divide-tertiary divide-y" role="list">
          {rows.map((v) => (
            <VersionRow
              canWrite={canWrite}
              key={v.version}
              onReview={() => setReviewing(v)}
              version={v}
            />
          ))}
        </div>
      </Card>
      {reviewing != null && (
        <ReviewDialog
          onClose={() => setReviewing(null)}
          orgSlug={orgSlug}
          slug={slug}
          updatedAt={reviewing.updated_at}
          version={reviewing.version}
        />
      )}
      {duplicating && (
        <DuplicateDialog
          name={swarm.data.name}
          onClose={() => setDuplicating(false)}
          orgSlug={orgSlug}
          slug={slug}
        />
      )}
    </div>
  )
}

/** A browser link to a directory at a commit, for a github.com URL. */
export function treeUrl(url: string, sha: string, path: string) {
  const base = url.replace(/\.git$/, '').replace(/\/$/, '')
  return /^https:\/\/github\.com\//.test(base)
    ? `${base}/tree/${sha}/${path.split('/').map(encodeURIComponent).join('/')}`
    : base
}

function DiffText({ text }: { text: string }) {
  return (
    <pre className="bg-secondary overflow-auto p-3 font-mono text-xs leading-5">
      {text.split('\n').map((line, i) => (
        <div
          className={cn(
            line.startsWith('+') && !line.startsWith('+++') && 'text-success',
            line.startsWith('-') && !line.startsWith('---') && 'text-danger',
            line.startsWith('@@') && 'text-tertiary',
          )}
          key={i}
        >
          {line || ' '}
        </div>
      ))}
    </pre>
  )
}

function DuplicateDialog({
  name,
  onClose,
  orgSlug,
  slug,
}: {
  name: string
  onClose: () => void
  orgSlug: string
  slug: string
}) {
  const [copy, setCopy] = useState(`${slug}-copy`)
  const duplicate = useMutation({
    mutationFn: () =>
      // The API limits a name to 200 characters.
      duplicateSwarm(orgSlug, slug, {
        name: `${name.slice(0, 193)} (copy)`,
        slug: copy,
      }),
    onError,
    onSuccess: (row) => {
      toast.success(`Made the editable swarm ${row.slug}`)
      onClose()
    },
  })
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Duplicate as editable</DialogTitle>
        </DialogHeader>
        <form
          className="flex flex-col gap-4"
          onSubmit={(e) => {
            e.preventDefault()
            if (copy && !duplicate.isPending) duplicate.mutate()
          }}
        >
          <p className="text-secondary text-sm">
            Copies the active version, with its files from git, into a new swarm
            that Imbi owns. The copy does not sync.
          </p>
          <Input
            aria-label="Slug of the copy"
            onChange={(e) => setCopy(e.target.value)}
            value={copy}
          />
          <DialogFooter>
            <Button onClick={onClose} type="button" variant="outline">
              Cancel
            </Button>
            <Button disabled={!copy || duplicate.isPending} type="submit">
              Duplicate
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function ReviewDialog({
  onClose,
  orgSlug,
  slug,
  updatedAt,
  version,
}: {
  onClose: () => void
  orgSlug: string
  slug: string
  updatedAt: string
  version: number
}) {
  const queryClient = useQueryClient()
  const diff = useQuery({
    queryFn: ({ signal }) =>
      getSwarmVersionDiff(orgSlug, slug, version, signal),
    queryKey: queryKeys.swarms(orgSlug, slug, 'versions', version, 'diff'),
  })
  const activate = useMutation({
    mutationFn: () => activateSwarm(orgSlug, slug, version, updatedAt),
    onError,
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.swarms(orgSlug, slug),
      })
      toast.success(`Version ${version} is active`)
      onClose()
    },
  })
  const d = diff.data
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent className="max-h-[calc(100vh-2rem)] overflow-auto sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>
            Review version {version}
            {d?.base_version != null && ` against version ${d.base_version}`}
          </DialogTitle>
        </DialogHeader>
        {diff.error && (
          <ErrorBanner error={diff.error} title="Failed to load the diff" />
        )}
        {d && (
          <div className="flex flex-col gap-4">
            <div>
              <div className="mb-1.5 text-sm font-medium">
                What this swarm can do
              </div>
              {d.capabilities.length === 0 ? (
                <p className="text-tertiary text-xs">
                  No callables, shell commands, repository settings, plugins, or
                  default-branch pushes.
                </p>
              ) : (
                <div className="flex flex-col gap-1 text-xs" role="list">
                  {d.capabilities.map((c) => (
                    <div
                      className="flex items-center gap-2"
                      key={c.label}
                      role="listitem"
                    >
                      {c.new && <Badge variant="warning">new</Badge>}
                      <span className="font-mono">{c.label}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
            {d.files.length === 0 ? (
              <p className="text-tertiary text-xs">No file changed.</p>
            ) : (
              d.files.map((f) => (
                <div className="border-tertiary rounded border" key={f.path}>
                  <div className="border-tertiary flex items-center gap-2 border-b px-3 py-1.5 text-xs">
                    <span className="font-mono">{f.path}</span>
                    <Badge variant="neutral">{f.status}</Badge>
                  </div>
                  <DiffText text={f.diff} />
                </div>
              ))
            )}
          </div>
        )}
        <Alert variant="warning">
          An active version runs shell commands and Python callables as the
          agent in each selected repository.
        </Alert>
        <DialogFooter>
          <Button onClick={onClose} variant="outline">
            Cancel
          </Button>
          <Button
            disabled={!d || activate.isPending}
            onClick={() => activate.mutate()}
          >
            Activate version {version}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function VersionRow({
  canWrite,
  onReview,
  version: v,
}: {
  canWrite: boolean
  onReview: () => void
  version: SwarmVersion
}) {
  return (
    <div
      className="flex items-center gap-3 px-5 py-2.5 text-sm"
      role="listitem"
    >
      <span className="w-10 font-medium">v{v.version}</span>
      <Badge variant={STATE_BADGE[v.state]}>{v.state}</Badge>
      <span className="text-tertiary font-mono text-xs">
        {shortSha(v.source_commit_sha)}
      </span>
      <span className="text-tertiary flex-1 text-xs">
        synced {formatRelativeDate(v.created_at)}
        {v.activated_by && ` · activated by ${v.activated_by}`}
      </span>
      {v.state === 'draft' && canWrite && (
        <Button onClick={onReview} size="sm" variant="outline">
          Review and activate
        </Button>
      )}
    </div>
  )
}
