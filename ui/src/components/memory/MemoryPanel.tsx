import { useState } from 'react'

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
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { RichMarkdown } from '@/components/ui/rich-markdown'
import { Sk } from '@/components/ui/skeleton'
import { Textarea } from '@/components/ui/textarea'
import { useUrlPatch } from '@/hooks/useUrlPatch'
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
  /** The caller can edit the files of the folder. The API checks too. */
  canEdit: boolean
  /** A folder such as `projects/billing-api/`. */
  folder: string
  orgSlug: string
}

/**
 * The memory files of one folder (ADR 0036): read, edit, history and
 * undo. The open file and the view are in the URL (`file`, `view`).
 */
export function MemoryPanel({ canEdit, folder, orgSlug }: MemoryPanelProps) {
  const [params, patch] = useUrlPatch()
  const path = params.get('file') ?? ''
  const raw = params.get('view') as null | View
  const view: View = raw && VIEWS.includes(raw) ? raw : 'read'
  const open = (next: { file?: null | string; view?: View }) =>
    patch({
      file: next.file === undefined ? path : next.file,
      view: next.view === 'read' || !next.view ? null : next.view,
    })
  const listing = useQuery({
    queryFn: ({ signal }) => listMemory(orgSlug, folder, signal),
    queryKey: memoryKey(orgSlug, 'folder', folder),
  })
  if (listing.error) {
    return <ErrorBanner error={listing.error} title="Failed to load memory" />
  }
  return (
    <div className="grid gap-4 md:grid-cols-[18rem_1fr]">
      <aside className="flex flex-col gap-2">
        {canEdit && (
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
            onDone={(saved) => open({ file: saved, view: 'read' })}
            orgSlug={orgSlug}
          />
        ) : path ? (
          <MemoryFileView
            canEdit={canEdit}
            folder={folder}
            onClose={() => open({ file: null, view: 'read' })}
            onView={(next) => open({ view: next })}
            orgSlug={orgSlug}
            path={path}
            view={view}
          />
        ) : (
          listing.data?.index && (
            <div
              className="document-markdown max-w-3xl text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0"
              onClickCapture={(e) => {
                // Index links are file names relative to the folder.
                const href = (e.target as Element)
                  .closest('a')
                  ?.getAttribute('href')
                if (!href?.endsWith('.md') || href.includes(':')) return
                e.preventDefault()
                open({ file: folder + href, view: 'read' })
              }}
            >
              <RichMarkdown>{listing.data.index}</RichMarkdown>
            </div>
          )
        )}
      </section>
    </div>
  )
}

/** A unified diff, with added and removed lines in color. */
function Diff({ text }: { text: string }) {
  if (!text) return null
  return (
    <pre className="border-secondary overflow-x-auto border-t px-3 py-2 font-mono text-xs">
      {text.split('\n').map((line, i) => (
        <div
          className={cn(
            line.startsWith('+') && 'text-success',
            line.startsWith('-') && 'text-danger',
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
  const target = file?.path ?? `${folder}${name.trim()}`
  const save = useMutation({
    mutationFn: () =>
      writeMemoryFile(orgSlug, target, content, file?.version ?? null),
    onSuccess: async (saved) => {
      await client.invalidateQueries({ queryKey: memoryKey(orgSlug) })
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
  folder,
  onClose,
  onView,
  orgSlug,
  path,
  view,
}: {
  canEdit: boolean
  folder: string
  onClose: () => void
  onView: (view: View) => void
  orgSlug: string
  path: string
  view: View
}) {
  const client = useQueryClient()
  const [confirming, setConfirming] = useState(false)
  const file = useQuery({
    queryFn: ({ signal }) => readMemoryFile(orgSlug, path, signal),
    queryKey: memoryKey(orgSlug, 'file', path),
    retry: false,
  })
  const remove = useMutation({
    mutationFn: () => deleteMemoryFile(orgSlug, path),
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: memoryKey(orgSlug) })
      onClose()
    },
  })
  // A deleted file keeps its history, so the history opens without it.
  if (file.error && view !== 'history') {
    return <ErrorBanner error={file.error} title="Failed to load the file" />
  }
  if (file.isLoading) return <Sk className="h-48" />
  const data = file.data
  return (
    <div className="flex flex-col gap-3">
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="text-primary text-base font-medium">
            {data?.title || path.slice(folder.length)}
          </h3>
          {data && (
            <p className="text-tertiary flex flex-wrap items-center gap-2 text-xs">
              <span className="font-mono">{data.path}</span>
              <TrustBadge trust={data.trust} />
              <span>
                v{data.version} by {data.author},{' '}
                <RelativeTime value={data.updated_at} />
              </span>
              {data.stale && <Badge variant="warning">Stale</Badge>}
            </p>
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
      {view === 'history' ? (
        <MemoryHistory canEdit={canEdit} orgSlug={orgSlug} path={path} />
      ) : view === 'edit' && data ? (
        <MemoryEditor
          file={data}
          folder={folder}
          key={data.version}
          onDone={() => onView('read')}
          orgSlug={orgSlug}
        />
      ) : (
        data && (
          <div className="document-markdown max-w-3xl text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
            <RichMarkdown>{data.content}</RichMarkdown>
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
    queryKey: memoryKey(orgSlug, 'revisions', path),
  })
  const revert = useMutation({
    mutationFn: (version: number) =>
      revertMemoryRevision(orgSlug, path, version),
    onSuccess: () => client.invalidateQueries({ queryKey: memoryKey(orgSlug) }),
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
            <Diff text={r.diff} />
          </li>
        ))}
      </ol>
    </div>
  )
}

function memoryKey(orgSlug: string, ...rest: string[]) {
  return ['memory', orgSlug, ...rest]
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
