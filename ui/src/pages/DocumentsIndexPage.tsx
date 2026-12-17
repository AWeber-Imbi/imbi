import { type ReactNode, useMemo, useState } from 'react'

import { useNavigate, useParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import { Search } from 'lucide-react'

import {
  createProjectTypeDocument,
  createUserDocument,
  deleteOrgDocument,
  listOrgDocuments,
  listProjectTypes,
  patchOrgDocument,
} from '@/api/endpoints'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { DocumentsFeed } from '@/components/documents/DocumentsFeed'
import {
  attachmentDisplay,
  documentTitle,
} from '@/components/documents/documentsHelpers'
import {
  DocumentsIndexTable,
  OPTIONAL_DOCUMENT_COLUMNS,
} from '@/components/documents/DocumentsIndexTable'
import {
  type DocumentsListContext,
  DocumentsTab,
} from '@/components/documents/DocumentsTab'
import { DocumentTabs, type ListTab } from '@/components/documents/DocumentTabs'
import { NewDocumentMenu } from '@/components/documents/NewDocumentMenu'
import type { DocumentsScope } from '@/components/documents/useDocumentsController'
import { useDocumentTabs } from '@/components/documents/useDocumentTabs'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Sk } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { usePageTitle } from '@/hooks/usePageTitle'
import { useUrlFlag, useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { useUserDisplayNames } from '@/hooks/useUserDisplayNames'
import { lastSearch } from '@/lib/lastSearch'
import type { Document, DocumentTemplate, ProjectType } from '@/types'

/** Attachment choice for a document created from the org-wide page. */
type AttachTarget = 'user' | `pt:${string}`

/**
 * Top-level Documents page: every document in the organization,
 * whichever vertex it is attached to, as an activity feed and an
 * index table with the attachment as the first column. Agent documents
 * are hidden until the user turns on "Show agent documents".
 */
// fallow-ignore-next-line complexity
export function DocumentsIndexPage() {
  usePageTitle('Documents')
  const { subAction, subId } = useParams<{
    subAction?: string
    subId?: string
  }>()
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug || ''

  // The list renders its own ZonePage (its New document menu needs the
  // list context). The reader, editor and skeletons get the same
  // padding here; the padding goes away when a ZonePage is inside.
  return (
    <div className="p-8 pt-24 has-[main]:p-0">
      {!orgSlug && <DocumentsIndexSkeleton />}
      {orgSlug && (
        <DocumentsIndexBody
          initialAction={subAction}
          initialDocumentId={subId}
          key={orgSlug}
          orgSlug={orgSlug}
        />
      )}
    </div>
  )
}

function AttachToPicker({
  currentUserName,
  onChange,
  projectTypes,
  value,
}: {
  currentUserName: string
  onChange: (value: AttachTarget) => void
  projectTypes: ProjectType[]
  value: AttachTarget
}) {
  return (
    <div className="flex items-center gap-2.5">
      <span className="text-secondary text-xs font-medium">Attach to</span>
      <Select onValueChange={(v) => onChange(v as AttachTarget)} value={value}>
        <SelectTrigger className="h-8 w-72">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="user">Personal — {currentUserName}</SelectItem>
          {projectTypes.map((pt) => (
            <SelectItem key={pt.slug} value={`pt:${pt.slug}`}>
              Project type — {pt.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  )
}

function DocumentsIndexBody({
  initialAction,
  initialDocumentId,
  orgSlug,
}: {
  initialAction?: string
  initialDocumentId?: string
  orgSlug: string
}) {
  const navigate = useNavigate()
  const [tab] = useUrlParam<ListTab>('tab', 'feed', ['feed', 'index'])
  // From an open document, go back to the list with its filters.
  const setTab = (next: ListTab) => {
    const params = new URLSearchParams(lastSearch('/documents'))
    if (next === 'feed') params.delete('tab')
    else params.set('tab', next)
    navigate(
      { pathname: '/documents', search: params.toString() },
      { replace: !initialDocumentId },
    )
  }
  const [search, setSearch] = useUrlSearch()
  const [attachTo, setAttachTo] = useState<AttachTarget>('user')
  const [showAgents, setShowAgents] = useUrlFlag('agents')

  const { data: projectTypes = [] } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listProjectTypes(orgSlug, signal),
    queryKey: ['projectTypes', orgSlug],
  })

  const { displayNames } = useUserDisplayNames()
  const { user } = useAuth()
  const currentUserEmail = user?.email ?? ''

  // Always load agent documents: a URL or a saved tab can name one. The
  // switch only filters the feed and the index (see `searched`).
  const scope = useMemo<DocumentsScope>(
    () => ({
      basePath: '/documents',
      commentsProjectId: null,
      create: (draft) =>
        attachTo === 'user'
          ? createUserDocument(orgSlug, currentUserEmail, draft)
          : createProjectTypeDocument(orgSlug, attachTo.slice(3), draft),
      list: (signal) =>
        listOrgDocuments(orgSlug, { include_agents: true }, signal),
      patch: (documentId, operations) =>
        patchOrgDocument(orgSlug, documentId, operations),
      queryKey: ['orgDocuments', orgSlug] as const,
      remove: (documentId) => deleteOrgDocument(orgSlug, documentId),
      templateContext: 'org',
    }),
    [orgSlug, attachTo, currentUserEmail],
  )

  const { data: documents } = useQuery({
    queryFn: ({ signal }) => scope.list(signal),
    queryKey: scope.queryKey,
  })
  const tabs = useDocumentTabs(orgSlug, initialDocumentId, documents)
  const searched = useMemo(
    () =>
      filterDocuments(
        sortByUpdated(
          (documents ?? []).filter(
            (d) => showAgents || d.attached_to?.kind !== 'agent',
          ),
        ),
        search,
      ),
    [documents, search, showAgents],
  )
  // One tab bar for the list and the reader; `content` is its panel.
  const tabFrame = (content: ReactNode) => (
    <DocumentTabs
      {...tabs}
      indexCount={searched.length}
      listTab={tab}
      onListTab={setTab}
    >
      {content}
    </DocumentTabs>
  )

  // Pre-select the attachment from the template's type where it is
  // unambiguous; 'global' and blank documents default to personal.
  const presetAttachment = (template?: DocumentTemplate) => {
    if (template?.type === 'project_type' && template.project_type_slugs[0]) {
      setAttachTo(`pt:${template.project_type_slugs[0]}`)
    } else {
      setAttachTo('user')
    }
  }

  const renderList = (ctx: DocumentsListContext) => (
    <DocumentsIndexList
      ctx={ctx}
      onCreate={(template) => {
        presetAttachment(template)
        ctx.onCreate(template)
      }}
      orgSlug={orgSlug}
      search={search}
      searched={searched}
      setSearch={setSearch}
      setShowAgents={setShowAgents}
      showAgents={showAgents}
      tab={tab}
      tabFrame={tabFrame}
    />
  )

  return (
    <DocumentsTab
      creatingPrelude={
        <AttachToPicker
          currentUserName={displayNames?.get(currentUserEmail) ?? 'you'}
          onChange={setAttachTo}
          projectTypes={projectTypes}
          value={attachTo}
        />
      }
      initialAction={initialAction}
      initialDocumentId={initialDocumentId}
      orgSlug={orgSlug}
      readerFrame={(document, actions, body) => (
        <ZonePage actions={actions} entity={documentTitle(document)}>
          {tabFrame(body)}
        </ZonePage>
      )}
      renderList={renderList}
      scope={scope}
    />
  )
}

function DocumentsIndexList({
  ctx,
  onCreate,
  orgSlug,
  search,
  searched,
  setSearch,
  setShowAgents,
  showAgents,
  tab,
  tabFrame,
}: {
  ctx: DocumentsListContext
  onCreate: (template?: DocumentTemplate) => void
  orgSlug: string
  search: string
  searched: Document[]
  setSearch: (value: string) => void
  setShowAgents: (value: boolean) => void
  showAgents: boolean
  tab: ListTab
  tabFrame: (content: ReactNode) => ReactNode
}) {
  const [hidden, setHidden] = useHiddenColumns('documents')
  return (
    <ZonePage
      actions={
        <NewDocumentMenu context="org" onCreate={onCreate} orgSlug={orgSlug} />
      }
    >
      {tabFrame(
        <>
          <div className="mb-6 flex items-center gap-3">
            <div className="relative max-w-md flex-1">
              <Search className="text-tertiary absolute top-1/2 left-3 size-4 -translate-y-1/2" />
              <Input
                aria-label="Search all documents"
                className="pl-10"
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search all documents"
                value={search}
              />
            </div>
            <label className="text-secondary flex items-center gap-2 text-xs font-medium">
              <Switch checked={showAgents} onCheckedChange={setShowAgents} />
              Show agent documents
            </label>
            {tab === 'index' && (
              <div className="ml-auto">
                <ColumnPicker
                  columns={OPTIONAL_DOCUMENT_COLUMNS}
                  hidden={hidden}
                  onChange={setHidden}
                />
              </div>
            )}
          </div>

          {tab === 'feed' && (
            <DocumentsFeed
              displayNames={ctx.displayNames}
              documents={searched}
              onOpen={ctx.onOpen}
            />
          )}
          {tab === 'index' && (
            <DocumentsIndexTable
              displayNames={ctx.displayNames}
              documents={searched}
              hidden={hidden}
              onTogglePin={ctx.onTogglePin}
            />
          )}
        </>,
      )}
    </ZonePage>
  )
}

function DocumentsIndexSkeleton() {
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div className="flex flex-col gap-2">
          <Sk h={24} w={180} />
          <Sk line w={280} />
        </div>
        <Sk h={32} r={6} w={200} />
      </div>
      <div className="flex gap-3">
        <Sk h={28} r={6} w={120} />
        <Sk h={28} r={6} w={120} />
      </div>
      <div className="space-y-3">
        {[0, 1, 2, 3, 4].map((i) => (
          <div className="border-tertiary rounded border p-4" key={i}>
            <Sk line w="40%" />
            <Sk className="mt-2" line w="80%" />
          </div>
        ))}
      </div>
    </div>
  )
}

function filterDocuments(documents: Document[], search: string): Document[] {
  const q = search.trim().toLowerCase()
  if (!q) return documents
  return documents.filter((n) => {
    const attached = attachmentDisplay(n)
    return [
      documentTitle(n),
      n.content,
      attached.name,
      attached.sub,
      n.attached_to?.team ?? '',
      n.created_by,
      n.created_by_name ?? '',
      n.tags.map((t) => t.name).join(' '),
    ]
      .join(' ')
      .toLowerCase()
      .includes(q)
  })
}

function sortByUpdated(documents: Document[]): Document[] {
  return [...documents].sort((a, b) =>
    (b.updated_at ?? b.created_at).localeCompare(a.updated_at ?? a.created_at),
  )
}
