import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { getOrgDocumentAnalytics } from '@/api/endpoints'
import { relativeShort } from '@/components/documents/documentsHelpers'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Sk } from '@/components/ui/skeleton'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useUrlParam } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import type { DocumentReadSummary } from '@/types'

type Mode = 'least-read' | 'most-read' | 'never-read' | 'stale'

const MODES: { description: string; id: Mode; label: string }[] = [
  {
    description: 'Documents with the most distinct readers',
    id: 'most-read',
    label: 'Most read',
  },
  {
    description: 'Read by someone, but not for a long time',
    id: 'stale',
    label: 'Stale',
  },
  {
    description: 'Read by at least one person, fewest readers first',
    id: 'least-read',
    label: 'Least read',
  },
  {
    description: 'Never opened by anyone',
    id: 'never-read',
    label: 'Never read',
  },
]

const ACCESSORS = {
  lastRead: (r: DocumentReadSummary) =>
    r.last_read_at ? new Date(r.last_read_at) : null,
  readers: (r: DocumentReadSummary) => r.readers,
  title: (r: DocumentReadSummary) => r.title || r.document_id,
  views: (r: DocumentReadSummary) => r.views,
}

const COLUMNS: [keyof typeof ACCESSORS, string, boolean][] = [
  ['title', 'Document', false],
  ['lastRead', 'Last read', false],
  ['readers', 'Readers', true],
  ['views', 'Views', true],
]

/**
 * Org-wide document readership.
 *
 * The point of this report is the bottom of the list, not the top:
 * `never-read` and `stale` are what tell you which documentation is not
 * carrying its weight. Counts are human reads only — agent fetches are
 * filtered out server-side.
 */
export function DocumentReadershipReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const [, patch] = useUrlPatch()
  const [mode, setMode] = useUrlParam<Mode>(
    'view',
    'most-read',
    MODES.map((m) => m.id),
  )

  const { data, isPending } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) =>
      getOrgDocumentAnalytics(orgSlug, { limit: 100, mode }, signal),
    queryKey: ['orgDocumentAnalytics', orgSlug, mode],
    staleTime: 60_000,
  })

  const active = MODES.find((m) => m.id === mode) ?? MODES[0]
  // 'never-read' rows have no reads by definition, so the read columns
  // would be a column of zeroes.
  const showCounts = mode !== 'never-read'

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <SegmentedControl
          ariaLabel="Readership view"
          onValueChange={(value) => {
            setMode(value as Mode)
            // A new view drops the column sort.
            patch({ dir: null, sort: null })
          }}
          value={mode}
        >
          {MODES.map((m) => (
            <SegmentedControlItem key={m.id} value={m.id}>
              {m.label}
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
        <span className="text-tertiary text-xs">{active.description}</span>
      </div>

      <div className="border-tertiary bg-primary rounded-lg border">
        {isPending ? (
          <ReadershipSkeleton showCounts={showCounts} />
        ) : !data || data.length === 0 ? (
          <div className="text-tertiary p-4 text-sm">
            {mode === 'never-read'
              ? 'Every document in this organization has been read.'
              : 'No documents match this view yet.'}
          </div>
        ) : (
          <ReadershipTable rows={data} showCounts={showCounts} />
        )}
      </div>
    </div>
  )
}

/** The table while a view loads: header and rows at their height. */
function ReadershipSkeleton({ showCounts }: { showCounts: boolean }) {
  return (
    <div aria-busy="true">
      <div className="border-tertiary flex gap-6 border-b px-4 py-2.5">
        <Sk h={12} w="40%" />
        <Sk h={12} w={70} />
        {showCounts && <Sk className="ml-auto" h={12} w={110} />}
      </div>
      {[0, 1, 2, 3, 4, 5].map((i) => (
        <div
          className="border-tertiary flex gap-6 border-b px-4 py-3 last:border-0"
          key={i}
        >
          <Sk h={13} w="40%" />
          <Sk h={13} w={70} />
          {showCounts && <Sk className="ml-auto" h={13} w={110} />}
        </div>
      ))}
    </div>
  )
}

/** Server order (by mode) until a header is clicked. */
function ReadershipTable({
  rows,
  showCounts,
}: {
  rows: DocumentReadSummary[]
  showCounts: boolean
}) {
  const { sorted, ...sort } = useSort(rows, ACCESSORS)
  const columns = showCounts ? COLUMNS : COLUMNS.slice(0, 2)
  return (
    <Table>
      <TableHeader>
        <TableRow className="hover:bg-transparent">
          {columns.map(([key, text, right]) => (
            <TableHead
              aria-sort={sort.ariaSort(key)}
              className={`text-tertiary h-auto px-4 py-2 font-normal ${right ? 'text-right' : ''}`}
              key={key}
            >
              <SortButton column={key} sort={sort}>
                {text}
              </SortButton>
            </TableHead>
          ))}
        </TableRow>
      </TableHeader>
      <TableBody className="text-secondary">
        {sorted.map((row) => (
          <TableRow key={row.document_id}>
            <TableCell className="truncate px-4 py-2">
              <Link
                className="text-primary hover:text-amber-text"
                to={`/documents/${encodeURIComponent(row.document_id)}`}
              >
                {row.title || row.document_id}
              </Link>
            </TableCell>
            <TableCell className="px-4 py-2">
              {row.last_read_at ? relativeShort(row.last_read_at) : '—'}
            </TableCell>
            {showCounts && (
              <>
                <TableCell className="px-4 py-2 text-right tabular-nums">
                  {row.readers}
                </TableCell>
                <TableCell className="px-4 py-2 text-right tabular-nums">
                  {row.views}
                </TableCell>
              </>
            )}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}
