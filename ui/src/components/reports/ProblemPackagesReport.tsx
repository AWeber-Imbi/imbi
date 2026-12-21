import { useMemo, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, Download, ShieldCheck } from 'lucide-react'

import { getProblemPackages } from '@/api/endpoints'
import {
  AdvisoryChips,
  SeverityBadge,
} from '@/components/packages/AdvisoryChips'
import { ComponentNotesDialog } from '@/components/packages/ComponentNotesDialog'
import { EnvironmentChips } from '@/components/packages/EnvironmentChips'
import { STATUS_KIND, statusLabel } from '@/components/packages/status'
import { useComponentGovernance } from '@/components/packages/useComponentGovernance'
import { Button } from '@/components/ui/button'
import { FilterPopover } from '@/components/ui/filter-popover'
import { Sk } from '@/components/ui/skeleton'
import { SortButton, useSort } from '@/components/ui/sortable'
import { StatCard } from '@/components/ui/stat-card'
import { StatusBadge } from '@/components/ui/status-badge'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { headerWithFilter } from '@/components/ui/table-controls'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { useExpandedKeys } from '@/hooks/useExpandedKeys'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { formatCount } from '@/lib/formatCount'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import { toggled } from '@/lib/utils'
import type { ProblemPackageRow } from '@/types'

import {
  applyFacets,
  EMPTY_FACETS,
  exportCsv,
  type FacetKey,
  facetOptions,
  type Facets,
  summarize,
} from './problem-packages'

const FACET_NAMES = Object.keys(EMPTY_FACETS) as FacetKey[]

export function ProblemPackagesReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const { user } = useAuth()
  const canWrite =
    user?.is_admin === true ||
    (user?.permissions ?? []).includes('component:write')

  const [params, patch] = useUrlPatch()
  const facets = useMemo(
    () =>
      Object.fromEntries(
        FACET_NAMES.map((f) => [f, new Set(params.getAll(f))]),
      ) as Facets,
    [params],
  )
  const [notesFor, setNotesFor] = useState<null | ProblemPackageRow>(null)
  const governance = useComponentGovernance(orgSlug)

  const { data, isError, isLoading } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getProblemPackages(orgSlug, signal),
    queryKey: queryKeys.problemPackages(orgSlug),
  })

  const rows = data?.rows ?? []
  const filtered = useMemo(() => applyFacets(rows, facets), [rows, facets])
  const stats = useMemo(() => summarize(filtered), [filtered])

  const toggle = (facet: FacetKey) => (slug: string) =>
    patch({ [facet]: toggled(facets[facet], slug) })

  if (isLoading) return <Sk className="h-96 w-full" />
  if (isError) {
    return (
      <p className="text-danger text-sm">
        Could not load the problem-packages report.
      </p>
    )
  }

  return (
    <div className="space-y-5">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <StatCard label="Projects affected" value={String(stats.projects)} />
        <StatCard
          label="Forbidden versions"
          value={String(stats.forbidden)}
          valueColor={
            stats.forbidden > 0 ? 'var(--text-color-danger)' : undefined
          }
        />
        <StatCard
          label="Deprecated versions"
          value={String(stats.deprecated)}
        />
        <StatCard label="Known advisories" value={String(stats.advisories)} />
      </div>

      <div className="border-tertiary bg-primary overflow-hidden rounded-lg border">
        <Toolbar
          facets={facets}
          filteredCount={filtered.length}
          onExport={() => exportCsv(filtered)}
          onReset={() =>
            patch(Object.fromEntries(FACET_NAMES.map((f) => [f, null])))
          }
          rows={rows}
          toggle={toggle}
          totalCount={rows.length}
        />
        {rows.length === 0 ? (
          <EmptyState />
        ) : (
          <FindingsTable
            canWrite={canWrite}
            filterFor={(key) => (
              <FilterPopover
                activeFilters={facets[key]}
                label={FACET_LABELS[key]}
                onToggle={toggle(key)}
                options={facetOptions(rows, facets, key)}
              />
            )}
            onOpenNotes={setNotesFor}
            rows={filtered}
          />
        )}
      </div>

      {data?.truncated && (
        <p className="text-tertiary text-xs">
          Showing the first{' '}
          {plural(rows.length, { one: '# finding', other: '# findings' })} —
          narrow the scope to see the rest.
        </p>
      )}
      <p className="text-tertiary text-xs">
        Only releases with an ingested SBoM appear here; a release deployed
        without one has no recorded dependencies.
      </p>

      {notesFor && (
        <ComponentNotesDialog
          canWrite={canWrite}
          componentReleaseId={notesFor.component_release_id}
          isPending={governance.isPending}
          onAddNote={(body) =>
            governance.addNote({
              body,
              componentReleaseId: notesFor.component_release_id,
            })
          }
          onOpenChange={(open) => !open && setNotesFor(null)}
          open
          orgSlug={orgSlug}
          purlName={notesFor.purl_name}
          version={notesFor.version}
        />
      )}
    </div>
  )
}

function EmptyState() {
  return (
    <div className="p-10 text-center">
      <ShieldCheck className="text-success mx-auto size-6" />
      <p className="text-secondary mt-3 text-sm">
        Nothing deployed is deprecated, forbidden, or carrying a known advisory.
      </p>
    </div>
  )
}

const FINDING_SORT = {
  advisories: (r) => (r.advisories ?? []).length,
  environments: (r) => (r.environments ?? []).length,
  notes: (r) => r.note_count,
  package: (r) => r.purl_name,
  project: (r) => r.project_name,
  status: (r) => r.status,
  team: (r) => r.team,
  version: (r) => r.version,
} satisfies Record<
  string,
  (row: ProblemPackageRow) => null | number | string | undefined
>

type FindingKey = keyof typeof FINDING_SORT

const FINDING_COLUMNS: { className: string; key: FindingKey; label: string }[] =
  [
    {
      className: 'px-[18px] py-2 font-medium',
      key: 'project',
      label: 'Project',
    },
    { className: 'px-4 py-2 font-medium', key: 'team', label: 'Team' },
    { className: 'px-4 py-2 font-medium', key: 'package', label: 'Package' },
    { className: 'px-4 py-2 font-medium', key: 'version', label: 'Version' },
    { className: 'px-4 py-2 font-medium', key: 'status', label: 'Status' },
    {
      className: 'px-4 py-2 font-medium',
      key: 'advisories',
      label: 'Advisories',
    },
    {
      className: 'px-4 py-2 font-medium',
      key: 'environments',
      label: 'Environments',
    },
    {
      className: 'px-[18px] py-2 text-right font-medium',
      key: 'notes',
      label: 'Notes',
    },
  ]

// fallow-ignore-next-line complexity
function FindingRow({
  canWrite,
  expanded,
  onOpenNotes,
  onToggle,
  row,
}: {
  canWrite: boolean
  expanded: boolean
  onOpenNotes: (row: ProblemPackageRow) => void
  onToggle: () => void
  row: ProblemPackageRow
}) {
  return (
    <>
      <TableRow className="border-tertiary border-t border-b-0 align-top">
        <TableCell className="px-[18px] py-2">
          <Button
            aria-label={`Toggle detail for ${row.project_name}`}
            className="text-tertiary hover:text-primary h-auto gap-2 p-0 hover:bg-transparent [&_svg]:size-3.5"
            onClick={onToggle}
            variant="ghost"
          >
            {expanded ? <ChevronDown /> : <ChevronRight />}
            <span className="text-primary text-xs font-medium">
              {row.project_name}
            </span>
          </Button>
        </TableCell>
        <TableCell className="text-secondary px-4 py-2 text-xs">
          {row.team ?? '—'}
        </TableCell>
        <TableCell className="px-4 py-2 font-mono text-xs">
          {row.purl_name}
        </TableCell>
        <TableCell className="px-4 py-2 font-mono text-xs">
          {row.version}
        </TableCell>
        <TableCell className="px-4 py-2">
          {row.status ? (
            <StatusBadge status={STATUS_KIND[row.status]}>
              {statusLabel(row.status)}
            </StatusBadge>
          ) : (
            <span className="text-tertiary text-xs">—</span>
          )}
          {row.status_inherited && (
            <span className="text-tertiary ml-1 text-[11px]">inherited</span>
          )}
        </TableCell>
        <TableCell className="px-4 py-2">
          <AdvisoryChips advisories={row.advisories ?? []} />
        </TableCell>
        <TableCell className="px-4 py-2">
          <EnvironmentChips environments={row.environments ?? []} />
        </TableCell>
        <TableCell className="px-[18px] py-2 text-right">
          <Button
            className="text-tertiary hover:text-primary h-auto p-0 text-xs font-normal hover:bg-transparent"
            onClick={() => onOpenNotes(row)}
            variant="ghost"
          >
            {row.note_count}
            {canWrite ? ' +' : ''}
          </Button>
        </TableCell>
      </TableRow>
      {expanded && (
        <TableRow className="border-b-0 hover:bg-transparent">
          <TableCell
            className="bg-secondary/40 px-[18px] py-2 text-xs"
            colSpan={8}
          >
            <span className="text-tertiary">Project types: </span>
            <span className="text-secondary">
              {(row.project_types ?? []).join(', ') || '—'}
            </span>
            {(row.advisories ?? []).length > 0 && (
              <div className="mt-1 space-y-0.5">
                {(row.advisories ?? []).map((advisory) => (
                  <div key={advisory.cve_id}>
                    <a
                      className="text-action"
                      href={advisory.url}
                      rel="noopener noreferrer"
                      target="_blank"
                    >
                      {advisory.cve_id}
                    </a>
                    <span className="ml-1.5">
                      <SeverityBadge advisory={advisory} />
                    </span>
                    {advisory.title ? ` — ${advisory.title}` : ''}
                    {advisory.description &&
                      advisory.description !== advisory.title && (
                        <p className="text-secondary mt-0.5 max-w-3xl">
                          {advisory.description}
                        </p>
                      )}
                  </div>
                ))}
              </div>
            )}
          </TableCell>
        </TableRow>
      )}
    </>
  )
}

// The facets with a column; Finding and Project type stay in the toolbar.
const HEADER_FACETS: Partial<Record<FindingKey, FacetKey>> = {
  environments: 'environments',
  package: 'ecosystems',
  team: 'teams',
}

function FindingsTable({
  canWrite,
  filterFor,
  onOpenNotes,
  rows,
}: {
  canWrite: boolean
  filterFor: (key: FacetKey) => React.ReactNode
  onOpenNotes: (row: ProblemPackageRow) => void
  rows: ProblemPackageRow[]
}) {
  const { isExpanded, toggle } = useExpandedKeys()
  const sort = useSort(rows, FINDING_SORT)
  return (
    <Table>
      <TableHeader>
        <TableRow className="text-overline border-b-0 text-left tracking-wide uppercase hover:bg-transparent">
          {FINDING_COLUMNS.map((c) => {
            const facet = HEADER_FACETS[c.key]
            const button = (
              <SortButton column={c.key} sort={sort}>
                {c.label}
              </SortButton>
            )
            return (
              <TableHead
                aria-sort={sort.ariaSort(c.key)}
                className={`text-tertiary h-auto ${c.className}`}
                key={c.key}
              >
                {facet ? headerWithFilter(button, filterFor(facet)) : button}
              </TableHead>
            )
          })}
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.length === 0 && (
          <TableRow className="hover:bg-transparent">
            <TableCell
              className="text-tertiary px-[18px] py-6 text-center text-xs"
              colSpan={FINDING_COLUMNS.length}
            >
              No findings match these filters.
            </TableCell>
          </TableRow>
        )}
        {sort.sorted.map((row) => {
          // Row identity, not array index: a filter change re-indexes
          // the list and would otherwise leave a different finding
          // showing as expanded.
          const key = `${row.project_id}:${row.component_release_id}`
          return (
            <FindingRow
              canWrite={canWrite}
              expanded={isExpanded(key)}
              key={key}
              onOpenNotes={onOpenNotes}
              onToggle={() => toggle(key)}
              row={row}
            />
          )
        })}
      </TableBody>
    </Table>
  )
}

const FACET_LABELS: Record<FacetKey, string> = {
  ecosystems: 'package type',
  environments: 'environment',
  findings: 'finding',
  projectTypes: 'project type',
  teams: 'team',
}

const TOOLBAR_FACETS: FacetKey[] = ['findings', 'projectTypes']

function Toolbar({
  facets,
  filteredCount,
  onExport,
  onReset,
  rows,
  toggle,
  totalCount,
}: {
  facets: Facets
  filteredCount: number
  onExport: () => void
  onReset: () => void
  rows: ProblemPackageRow[]
  toggle: (facet: FacetKey) => (slug: string) => void
  totalCount: number
}) {
  const active = (Object.keys(facets) as FacetKey[]).some(
    (key) => facets[key].size > 0,
  )
  return (
    <div className="border-tertiary flex flex-wrap items-center gap-4 border-b px-[18px] py-2.5">
      {TOOLBAR_FACETS.map((key) => (
        <div className="flex items-center gap-1" key={key}>
          <span className="text-tertiary text-sm font-medium capitalize">
            {FACET_LABELS[key]}
          </span>
          <FilterPopover
            activeFilters={facets[key]}
            label={FACET_LABELS[key]}
            onToggle={toggle(key)}
            options={facetOptions(rows, facets, key)}
          />
        </div>
      ))}
      <span className="text-tertiary text-xs">
        {formatCount(filteredCount)} of{' '}
        {plural(totalCount, { one: '# finding', other: '# findings' })}
      </span>
      <div className="ml-auto flex items-center gap-2">
        {active && (
          <Button
            className="text-action h-auto p-0 text-xs hover:bg-transparent"
            onClick={onReset}
            variant="ghost"
          >
            Reset
          </Button>
        )}
        <Button onClick={onExport} size="sm" type="button" variant="ghost">
          <Download className="size-3.5" />
          CSV
        </Button>
      </div>
    </div>
  )
}
