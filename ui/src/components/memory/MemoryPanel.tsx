import { useCallback, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { History, Pencil, Plus, Trash2 } from 'lucide-react'

import {
  deleteMemoryFile,
  listMemory,
  listMemoryRevisions,
  type MemoryFile,
  type MemoryFileSummary,
  type MemoryRevision,
  readMemoryFile,
  revertMemoryRevision,
  writeMemoryFile,
} from '@/api/memory'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { DiffText } from '@/components/ui/diff-text'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { RichMarkdown } from '@/components/ui/rich-markdown'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge } from '@/components/ui/status-badge'
import { Textarea } from '@/components/ui/textarea'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'

const VIEWS = ['read', 'edit', 'history', 'new'] as const
type View = (typeof VIEWS)[number]

const NEW_FILE = `---
type: note
description: What this file is about
---

`

const TRUST: Record<
  MemoryFileSummary['trust'],
  { label: string; variant: 'info' | 'neutral' | 'warning' }
> = {
  agent: { label: 'Agent', variant: 'info' },
  external: { label: 'Outside Imbi', variant: 'warning' },
  member: { label: 'Member', variant: 'neutral' },
  person: { label: 'Person', variant: 'neutral' },
}

interface MemoryPanelProps {
  /** A folder such as `projects/billing-api/`. */
  folder: string
  /**
   * The folder is the caller's own: they edit its `preferences.md` and
   * undo its edits with no permission.
   */
  own?: boolean
}

/**
 * The memory files of one folder (ADR 0036): read, edit, history and
 * undo. The open file and the view are in the URL (`file`, `view`).
 */
export function MemoryPanel({ folder, own = false }: MemoryPanelProps) {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const canWrite = useHasPermission('memory:write', orgSlug)
  const [params, patch] = useUrlPatch()
  const path = params.get('file') ?? ''
  // Only the person edits people/<email>/preferences.md (the API rule).
  const canEdit =
    folder.startsWith('people/') && path === `${folder}preferences.md`
      ? own
      : canWrite
  const raw = params.get('view') as null | View
  const view: View = raw && VIEWS.includes(raw) ? raw : 'read'
  const open = (next: { file?: null | string; view?: View }) =>
    patch({
      file: next.file === undefined ? path : next.file,
      view: next.view === 'read' || !next.view ? null : next.view,
    })
  const listing = useQuery({
    queryFn: ({ signal }) => listMemory(orgSlug, folder, signal),
    queryKey: queryKeys.memory(orgSlug, 'folder', folder),
  })
  // Index links are file names relative to the folder.
  const linkTo = useCallback(
    (href: string) =>
      href.endsWith('.md') && !href.includes(':')
        ? `?${new URLSearchParams({ file: folder + href })}`
        : undefined,
    [folder],
  )
  const listingError = listing.error && (
    <ErrorBanner error={listing.error} title="Failed to load memory" />
  )
  // A failed refetch keeps the panel, so an open draft is not lost.
  if (listingError && !listing.data) return listingError
  return (
    <div className="grid gap-4 md:grid-cols-[18rem_1fr]">
      <aside className="flex flex-col gap-2">
        {listingError}
        {canWrite && (
          <Button
            className="self-start"
            onClick={() => open({ file: null, view: 'new' })}
            size="sm"
            variant="outline"
          >
            <Plus className="size-4" /> New file
          </Button>
        )}
        {listing.isLoading ? (
          <Sk className="h-24" />
        ) : listing.data?.files.length ? (
          <ul className="flex flex-col">
            {listing.data.files.map((f) => (
              <li key={f.path}>
                <button
                  aria-current={f.path === path ? 'page' : undefined}
                  className={cn(
                    'w-full rounded-md px-2 py-1.5 text-left hover:bg-secondary',
                    f.path === path && 'bg-secondary',
                  )}
                  onClick={() => open({ file: f.path, view: 'read' })}
                  type="button"
                >
                  <div className="text-primary flex items-center gap-2 text-sm">
                    <span className="truncate">{f.title || f.path}</span>
                    {f.trust === 'external' && <TrustBadge trust={f.trust} />}
                  </div>
                  <div className="text-tertiary truncate font-mono text-xs">
                    {f.path.slice(folder.length)}
                  </div>
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-tertiary text-sm">No memory files yet.</p>
        )}
      </aside>
      <section className="min-w-0">
        {view === 'new' ? (
          <MemoryEditor
            folder={folder}
            key={`${orgSlug}/${folder}`}
            onDone={(saved) => open({ file: saved, view: 'read' })}
            orgSlug={orgSlug}
          />
        ) : path ? (
          <MemoryFileView
            canEdit={canEdit}
            canRevert={own || canEdit}
            folder={folder}
            onView={(next) => open({ view: next })}
            orgSlug={orgSlug}
            path={path}
            view={view}
          />
        ) : (
          listing.data?.index && (
            <div className="document-markdown max-w-3xl text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
              <RichMarkdown deferImages linkTo={linkTo}>
                {listing.data.index}
              </RichMarkdown>
            </div>
          )
        )}
      </section>
    </div>
  )
}

function MemoryEditor({
  file,
  folder,
  onDone,
  orgSlug,
}: {
  file?: MemoryFile
  folder: string
  onDone: (path: string) => void
  orgSlug: string
}) {
  const client = useQueryClient()
  const [name, setName] = useState('')
  const [content, setContent] = useState(file?.content ?? NEW_FILE)
  // Keep the version the draft started from: a newer version from a
  // refetch must not replace the draft, and the save then gets a conflict.
  const [version] = useState(file?.version ?? null)
  const target = file?.path ?? `${folder}${name.trim()}`
  const save = useMutation({
    mutationFn: () => writeMemoryFile(orgSlug, target, content, version),
    onSuccess: async (saved) => {
      await client.invalidateQueries({ queryKey: queryKeys.memory(orgSlug) })
      onDone(saved.path)
    },
  })
  return (
    <form
      className="flex flex-col gap-3"
      onSubmit={(e) => {
        e.preventDefault()
        save.mutate()
      }}
    >
      {!file && (
        <label className="flex flex-col gap-1 text-sm">
          File name
          <Input
            disabled={save.isPending}
            onChange={(e) => setName(e.target.value)}
            placeholder="notes.md"
            required
            value={name}
          />
        </label>
      )}
      <Textarea
        aria-label="Content"
        className="min-h-80 font-mono text-sm"
        // Edits made during a save would be lost when the save ends.
        disabled={save.isPending}
        onChange={(e) => setContent(e.target.value)}
        value={content}
      />
      {save.error && (
        <ErrorBanner error={save.error} title="Failed to save the file" />
      )}
      <div className="flex gap-2">
        <Button disabled={save.isPending} size="sm" type="submit">
          Save
        </Button>
        <Button
          onClick={() => onDone(file?.path ?? '')}
          size="sm"
          type="button"
          variant="ghost"
        >
          Cancel
        </Button>
      </div>
    </form>
  )
}

// fallow-ignore-next-line complexity
function MemoryFileView({
  canEdit,
  canRevert,
  folder,
  onView,
  orgSlug,
  path,
  view,
}: {
  canEdit: boolean
  canRevert: boolean
  folder: string
  onView: (view: View) => void
  orgSlug: string
  path: string
  view: View
}) {
  const client = useQueryClient()
  const [confirming, setConfirming] = useState(false)
  const file = useQuery({
    queryFn: ({ signal }) => readMemoryFile(orgSlug, path, signal),
    queryKey: queryKeys.memory(orgSlug, 'file', path),
    retry: false,
  })
  const remove = useMutation({
    mutationFn: () => deleteMemoryFile(orgSlug, path),
    onSuccess: () => {
      // Drop the file first: a refetch of a deleted file gets a 404.
      client.removeQueries({
        queryKey: queryKeys.memory(orgSlug, 'file', path),
      })
      // The history of the deleted file has the Undo.
      onView('history')
      void client.invalidateQueries({ queryKey: queryKeys.memory(orgSlug) })
    },
  })
  const fileError = file.error && (
    <ErrorBanner error={file.error} title="Failed to load the file" />
  )
  // A failed refetch keeps the open editor, so its draft is not lost.
  const editing = view === 'edit' && file.data
  // A deleted file keeps its history, so the history opens without it.
  if (fileError && view !== 'history' && !editing) return fileError
  if (file.isLoading) return <Sk className="h-48" />
  // A failed refetch keeps the old data: a deleted file has no data.
  const data = file.isError ? undefined : file.data
  return (
    <div className="flex flex-col gap-3">
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="text-primary text-base font-medium">
            {data?.title || path.slice(folder.length)}
          </h3>
          {data && (
            <div className="text-tertiary flex flex-wrap items-center gap-2 text-xs">
              <span className="font-mono">{data.path}</span>
              <TrustBadge trust={data.trust} />
              <span>
                v{data.version} by {data.author},{' '}
                <RelativeTime value={data.updated_at} />
              </span>
              {data.stale && <StatusBadge status="warning">Stale</StatusBadge>}
            </div>
          )}
        </div>
        <div className="flex gap-1">
          {canEdit && data && view !== 'edit' && (
            <Button onClick={() => onView('edit')} size="sm" variant="outline">
              <Pencil className="size-4" /> Edit
            </Button>
          )}
          <Button
            onClick={() => onView(view === 'history' ? 'read' : 'history')}
            size="sm"
            variant={view === 'history' ? 'secondary' : 'outline'}
          >
            <History className="size-4" /> History
          </Button>
          {canEdit && data && (
            <Button
              aria-label="Delete file"
              onClick={() => setConfirming(true)}
              size="sm"
              variant="ghost"
            >
              <Trash2 className="size-4" />
            </Button>
          )}
        </div>
      </header>
      {remove.error && (
        <ErrorBanner error={remove.error} title="Failed to delete the file" />
      )}
      {editing && fileError}
      {view === 'history' ? (
        <MemoryHistory canEdit={canRevert} orgSlug={orgSlug} path={path} />
      ) : editing ? (
        <MemoryEditor
          file={editing}
          folder={folder}
          key={`${orgSlug}/${path}`}
          onDone={() => onView('read')}
          orgSlug={orgSlug}
        />
      ) : (
        data && (
          <div className="document-markdown max-w-3xl text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
            <RichMarkdown deferImages>{data.content}</RichMarkdown>
          </div>
        )
      )}
      <ConfirmDialog
        description="The file goes away. Its history stays, so you can undo the delete."
        onCancel={() => setConfirming(false)}
        onConfirm={() => {
          setConfirming(false)
          remove.mutate()
        }}
        open={confirming}
        title={`Delete ${path}?`}
      />
    </div>
  )
}

function MemoryHistory({
  canEdit,
  orgSlug,
  path,
}: {
  canEdit: boolean
  orgSlug: string
  path: string
}) {
  const client = useQueryClient()
  const revisions = useQuery({
    queryFn: ({ signal }) => listMemoryRevisions(orgSlug, path, signal),
    queryKey: queryKeys.memory(orgSlug, 'revisions', path),
  })
  const revert = useMutation({
    mutationFn: (version: number) =>
      revertMemoryRevision(orgSlug, path, version),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: queryKeys.memory(orgSlug) }),
  })
  if (revisions.error) {
    return (
      <ErrorBanner error={revisions.error} title="Failed to load the history" />
    )
  }
  if (revisions.isLoading) return <Sk className="h-48" />
  return (
    <div className="flex flex-col gap-3">
      {revert.error && (
        <ErrorBanner error={revert.error} title="Failed to undo the edit" />
      )}
      <ol className="flex flex-col gap-3">
        {(revisions.data ?? []).map((r) => (
          <li className="border-secondary rounded-md border" key={r.version}>
            <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs">
              <span className="text-secondary flex flex-wrap items-center gap-2">
                <span className="text-primary font-medium">v{r.version}</span>
                {r.deleted ? 'Deleted' : 'Edited'} by {r.author}
                {sourceNote(r)}
                <TrustBadge trust={r.trust} />
                <RelativeTime value={r.at} />
              </span>
              {canEdit && (
                <Button
                  disabled={revert.isPending}
                  onClick={() => revert.mutate(r.version)}
                  size="sm"
                  variant="ghost"
                >
                  Undo
                </Button>
              )}
            </div>
            {r.diff && (
              <DiffText
                className="border-secondary border-t bg-transparent px-3 py-2"
                text={r.diff}
              />
            )}
          </li>
        ))}
      </ol>
    </div>
  )
}

function sourceNote(r: MemoryRevision): string {
  const s = r.source
  if (s.kind === 'agent' && s.ticket) return ` (agent, ${s.ticket})`
  if (s.kind === 'workflow' && s.workflow) return ` (workflow ${s.workflow})`
  return ''
}

function TrustBadge({ trust }: { trust: MemoryFileSummary['trust'] }) {
  const t = TRUST[trust]
  return <Badge variant={t.variant}>{t.label}</Badge>
}
