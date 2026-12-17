import { FileText, Pin } from 'lucide-react'

import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import {
  headerWithFilter as header,
  useTableFacets,
  useTableSort,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { UserIdentity } from '@/components/ui/user-identity'
import { cn } from '@/lib/utils'
import type { Document } from '@/types'

import { DocumentTagsCell } from './DocumentRowCells'
import {
  ATTACHMENT_KIND_LABELS,
  attachmentDisplay,
  deriveExcerpt,
  documentTitle,
  formatUpdated,
} from './documentsHelpers'

/** The columns the column picker can hide. */
export const OPTIONAL_DOCUMENT_COLUMNS: [string, string][] = [
  ['attached', 'Attached to'],
  ['tags', 'Tags'],
  ['author', 'Author'],
  ['updated', 'Updated'],
]

interface Props {
  displayNames?: Map<string, string>
  documents: Document[]
  /** The optional columns the user hid. */
  hidden: string[]
  onTogglePin: (document: Document) => void
}

const FACET_KEYS = ['author', 'kind', 'tag'] as const
type FacetKey = (typeof FACET_KEYS)[number]
const SORT_KEYS = ['attached', 'author', 'title', 'updated'] as const
type SortKey = (typeof SORT_KEYS)[number]

/**
 * The "Index" view of the org-wide Documents page: every document,
 * with the attachment (project, project type, or user) as the first
 * column. A row opens the document.
 */
export function DocumentsIndexTable({
  displayNames,
  documents,
  hidden,
  onTogglePin,
}: Props) {
  const authorName = (d: Document) =>
    // Same fallback as the Author cell's UserIdentity.
    d.created_by_name ||
    displayNames?.get(d.created_by) ||
    d.created_by.split('@')[0]
  const sortValue = (d: Document, key: SortKey): string => {
    if (key === 'attached') return attachmentDisplay(d).name
    if (key === 'author') return authorName(d)
    if (key === 'title') return documentTitle(d)
    return d.updated_at ?? d.created_at
  }
  const { sortButton, sorted } = useTableSort(SORT_KEYS, sortValue)
  const { facet, matches } = useTableFacets(FACET_KEYS, facetValues, documents)
  const rows = sorted(documents.filter(matches))
  const authorLabel = (email: string) => {
    const d = documents.find((n) => n.created_by === email)
    return d ? authorName(d) : email
  }
  const tagNames = Object.fromEntries(
    documents.flatMap((d) => d.tags.map((t) => [t.slug, t.name])),
  )

  const columns: AdminTableColumn<Document>[] = [
    {
      header: header(
        sortButton('attached', 'Attached to'),
        facet(
          'kind',
          'Attached to',
          (s) =>
            ATTACHMENT_KIND_LABELS[s as keyof typeof ATTACHMENT_KIND_LABELS] ??
            s,
        ),
      ),
      key: 'attached',
      render: (d) => {
        const attached = attachmentDisplay(d)
        return (
          <div className="min-w-0">
            <div className="text-primary truncate font-medium">
              {attached.name}
            </div>
            {attached.sub && (
              <div className="text-tertiary truncate text-xs">
                {attached.sub}
              </div>
            )}
          </div>
        )
      },
    },
    {
      header: sortButton('title', 'Document'),
      key: 'title',
      render: (d) => (
        <div className="flex min-w-0 items-start gap-2.5">
          <span className="bg-info text-info mt-0.5 inline-flex size-5.5 shrink-0 items-center justify-center rounded-md">
            <FileText className="size-3" />
          </span>
          <div className="min-w-0">
            <div className="text-primary flex items-center gap-1.5 font-medium">
              <span className="truncate">{documentTitle(d)}</span>
              {d.is_pinned && (
                <Pin className="text-warning size-3 shrink-0 rotate-45" />
              )}
            </div>
            <div className="text-tertiary truncate text-xs">
              {deriveExcerpt(d.content)}
            </div>
          </div>
        </div>
      ),
    },
    {
      header: header(
        'Tags',
        facet('tag', 'Tags', (s) => tagNames[s] ?? s),
      ),
      key: 'tags',
      render: (d) => <DocumentTagsCell document={d} />,
    },
    {
      header: header(
        sortButton('author', 'Author'),
        facet('author', 'Author', authorLabel),
      ),
      key: 'author',
      render: (d) => (
        <UserIdentity
          displayName={d.created_by_name ?? undefined}
          displayNames={displayNames}
          email={d.created_by}
          size="small"
        />
      ),
    },
    {
      cellAlign: 'right',
      header: sortButton('updated', 'Updated'),
      key: 'updated',
      render: (d) => (
        <span className="text-tertiary font-mono text-xs whitespace-nowrap">
          {formatUpdated(d)}
        </span>
      ),
    },
  ]

  return (
    <AdminTable
      actions={(d) => {
        const label = d.is_pinned ? 'Unpin document' : 'Pin document'
        return (
          <IconTooltip label={label}>
            <Button
              aria-label={label}
              className="size-7"
              onClick={() => onTogglePin(d)}
              size="icon"
              variant="ghost"
            >
              <Pin
                className={cn(
                  'size-3.5',
                  d.is_pinned ? 'text-warning' : 'text-tertiary',
                )}
              />
            </Button>
          </IconTooltip>
        )
      }}
      columns={columns}
      emptyMessage="No documents match."
      getRowHref={(d) => `/documents/${encodeURIComponent(d.id)}`}
      getRowKey={(d) => d.id}
      getRowLabel={(d) => documentTitle(d)}
      hiddenColumns={hidden}
      rows={rows}
    />
  )
}

function facetValues(d: Document, key: FacetKey): string[] {
  if (key === 'author') return [d.created_by]
  if (key === 'tag') return d.tags.map((t) => t.slug)
  return d.attached_to ? [d.attached_to.kind] : []
}
