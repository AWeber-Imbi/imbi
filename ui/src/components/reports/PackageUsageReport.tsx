import { useEffect, useMemo, useState } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import {
  ChevronDown,
  Loader2,
  Package,
  Plus,
  Search,
  SquarePen,
} from 'lucide-react'

import { getComponentUsage, searchComponents } from '@/api/endpoints'
import { AddAdvisoryDialog } from '@/components/packages/AddAdvisoryDialog'
import { AdvisoryChips } from '@/components/packages/AdvisoryChips'
import { ComponentNotesDialog } from '@/components/packages/ComponentNotesDialog'
import { ComponentStatusMenu } from '@/components/packages/ComponentStatusMenu'
import { EnvironmentChips } from '@/components/packages/EnvironmentChips'
import { useComponentGovernance } from '@/components/packages/useComponentGovernance'
import { Button } from '@/components/ui/button'
import { FilterPopover } from '@/components/ui/filter-popover'
import { Input } from '@/components/ui/input'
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
import { headerWithFilter } from '@/components/ui/table-controls'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { useExpandedKeys } from '@/hooks/useExpandedKeys'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { formatCount } from '@/lib/formatCount'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { toggled } from '@/lib/utils'
import type {
  ComponentSearchResult,
  ComponentUsage,
  ComponentUsageVersion,
} from '@/types'

import {
  EMPTY_FACETS,
  facetsAreEmpty,
  filterUsageVersions,
  type UsageFacetKey,
  usageFacetOptions,
  type UsageFacets,
  usageRows,
} from './package-usage'

/** localStorage key for the recently-viewed package list. */
const RECENT_KEY = 'imbi.packageUsage.recent'
const RECENT_LIMIT = 8

const FACET_LABEL: Record<UsageFacetKey, string> = {
  environment: 'Environment',
  project_type: 'Project type',
  team: 'Team',
}

// Environment filters from its column header; the other two describe
// deployments the table has no column for.
const FACET_KEYS: UsageFacetKey[] = ['project_type', 'team']

/** One row of the search dropdown, whether a hit or a recent package. */
interface Option {
  ecosystem?: string
  id: string
  meta?: string
  name: string
}

interface RecentPackage {
  ecosystem?: string
  id: string
  purl_name: string
}

const LIST_ID = 'package-search-results'
const optionId = (i: number) => `${LIST_ID}-${i}`

// No facet selected, and the order of the versions table is the default.
const NO_FACETS = Object.fromEntries(
  ['dir', 'sort', ...Object.keys(EMPTY_FACETS)].map((k) => [k, null]),
)

export function PackageUsageReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const { user } = useAuth()
  const canWrite =
    user?.is_admin === true ||
    (user?.permissions ?? []).includes('component:write')

  const [params, patch] = useUrlPatch()
  const componentId = params.get('component') ?? ''
  // `q` is what was submitted, not what is being typed. A keystroke-driven
  // search bills a full catalog match per character and lands most of
  // its answers in the bin — the reader is typing toward a name they
  // already know, so the useful query is the one they finish.
  const query = params.get('q') ?? ''
  const [search, setSearch] = useState(query)
  // Back or a link that changes the search changes the text in the box.
  useEffect(() => setSearch(query), [query])
  const [recent, setRecent] = useState<RecentPackage[]>(readRecent)
  const ecosystems = new Set(params.getAll('ecosystem'))
  const facets = useMemo<UsageFacets>(
    () =>
      Object.fromEntries(
        Object.keys(EMPTY_FACETS).map((k) => [k, new Set(params.getAll(k))]),
      ) as UsageFacets,
    [params],
  )

  // One selected ecosystem narrows the search server-side, which is
  // the case worth a round trip: the reader picked "npm" to stop
  // seeing pypi. Several selected is a client-side trim of the page
  // that came back — the endpoint takes one ecosystem, and widening it
  // to a list to serve a rare selection is not worth the query.
  const serverEcosystem = ecosystems.size === 1 ? [...ecosystems][0] : ''

  const results = useQuery({
    enabled: !!orgSlug && !!query,
    queryFn: ({ signal }) =>
      searchComponents(
        orgSlug,
        { ecosystem: serverEcosystem, limit: 25, q: query },
        signal,
      ),
    queryKey: queryKeys.componentSearch(orgSlug, query, serverEcosystem),
  })

  // The catalog line's counts, and the package-type facet's options.
  // An empty `q` returns totals and no rows, so this is the cheap
  // request — it never walks the catalog to build a list the screen
  // then throws away.
  const catalog = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => searchComponents(orgSlug, { limit: 1 }, signal),
    queryKey: queryKeys.componentSearch(orgSlug, '', ''),
  })

  const usage = useQuery({
    enabled: !!orgSlug && !!componentId,
    queryFn: ({ signal }) => getComponentUsage(orgSlug, componentId, signal),
    queryKey: queryKeys.componentUsage(orgSlug, componentId),
  })

  // Remember what was opened, not what was searched for: the dropdown's
  // value to a returning reader is "the package I was just looking at".
  useEffect(() => {
    const pkg = usage.data
    if (!pkg) return
    setRecent((prev) => {
      const next = [
        { ecosystem: pkg.ecosystem, id: pkg.id, purl_name: pkg.purl_name },
        ...prev.filter((entry) => entry.id !== pkg.id),
      ].slice(0, RECENT_LIMIT)
      writeRecent(next)
      return next
    })
  }, [usage.data])

  // Selecting keeps the term that found the package. Clearing it
  // would flip the still-open dropdown back to the recents list,
  // which reads as the search having been thrown away.
  //
  // The usage facets describe one package's deployments. Carried into
  // the next package they filter its table against teams and
  // environments it may have none of, which reads as an empty report
  // under a filter bar naming values the new table does not offer. The
  // ecosystem selection belongs to the search, so it stays.
  const select = (id: string) => patch({ ...NO_FACETS, component: id })

  const runSearch = (next: string) => {
    // A new search retires the package on screen. Leaving the previous
    // package's table up while a different query runs reads as that
    // query's answer, and the search is slow enough for someone to act
    // on the wrong table before it is replaced.
    patch(next ? { ...NO_FACETS, component: null, q: next } : { q: null })
  }

  const rows = useMemo(
    () => (usage.data ? usageRows(usage.data) : []),
    [usage.data],
  )
  const reset = () => {
    patch({ ...NO_FACETS, ecosystem: null })
  }
  const toggleFacet = (key: UsageFacetKey, slug: string) =>
    patch({ [key]: toggled(facets[key], slug) })

  const totals = catalog.data?.ecosystem_totals ?? {}
  const hits = (results.data?.data ?? []).filter(
    (hit) => ecosystems.size < 2 || ecosystems.has(hit.ecosystem),
  )
  // The server total counts what it matched for `serverEcosystem`. Once
  // the browser trims the page down to several selected ecosystems that
  // number describes rows the reader excluded, so the visible set is
  // the only honest count left.
  const total = ecosystems.size < 2 ? (results.data?.total ?? 0) : hits.length

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <div className="w-96 shrink-0">
          <PackageSearch
            hits={hits}
            isSearching={results.isFetching}
            onSearch={runSearch}
            onSelect={select}
            query={query}
            recent={recent}
            search={search}
            setSearch={setSearch}
            total={total}
          />
        </div>
        <FilterPopover
          activeFilters={ecosystems}
          label="Package type"
          onClear={() => patch({ ecosystem: null })}
          onToggle={(slug) => patch({ ecosystem: toggled(ecosystems, slug) })}
          options={Object.entries(totals)
            .sort(([a], [b]) => a.localeCompare(b))
            .map(([name, count]) => ({ count, label: name, slug: name }))}
          variant="button"
        />
        {FACET_KEYS.map((key) => (
          <FilterPopover
            activeFilters={facets[key]}
            key={key}
            label={FACET_LABEL[key]}
            onClear={() => patch({ [key]: null })}
            onToggle={(slug) => toggleFacet(key, slug)}
            options={usageFacetOptions(rows, facets, key)}
            variant="button"
          />
        ))}
        <Button className="h-8 text-xs" onClick={reset} variant="ghost">
          Reset
        </Button>
        <div className="text-tertiary ml-auto text-xs">
          <CatalogSummary
            ecosystems={ecosystems}
            facets={facets}
            totals={totals}
          />
        </div>
      </div>

      {!componentId && <EmptyPrompt />}
      {componentId && usage.isLoading && <UsageSkeleton />}
      {componentId && usage.isError && (
        <p className="text-danger text-sm">Could not load this package.</p>
      )}
      {componentId && usage.data && (
        // Keyed by package so switching packages remounts the detail —
        // expanded version rows and any open dialog belong to the
        // package that was on screen, not the one replacing it.
        <PackageDetail
          canWrite={canWrite}
          environmentFilter={
            <FilterPopover
              activeFilters={facets.environment}
              label={FACET_LABEL.environment}
              onClear={() => patch({ environment: null })}
              onToggle={(slug) => toggleFacet('environment', slug)}
              options={usageFacetOptions(rows, facets, 'environment')}
            />
          }
          facets={facets}
          key={usage.data.id}
          orgSlug={orgSlug}
          pkg={usage.data}
        />
      )}
    </div>
  )
}

function CatalogSummary({
  ecosystems,
  facets,
  totals,
}: {
  ecosystems: Set<string>
  facets: UsageFacets
  totals: Record<string, number>
}) {
  const selected =
    ecosystems.size +
    facets.environment.size +
    facets.project_type.size +
    facets.team.size
  if (selected > 0) {
    return (
      <>{`${plural(selected, { one: '# filter', other: '# filters' })} applied`}</>
    )
  }
  const entries = Object.entries(totals).sort(([a], [b]) => a.localeCompare(b))
  const indexed = entries.reduce((sum, [, count]) => sum + count, 0)
  if (indexed === 0) return null
  const detail = entries
    .map(([name, count]) => `${name} ${count.toLocaleString()}`)
    .join(' · ')
  return <>{`${indexed.toLocaleString()} packages indexed · ${detail}`}</>
}

function EmptyPrompt() {
  return (
    <div className="border-tertiary bg-primary rounded-lg border p-10 text-center">
      <Package className="text-tertiary mx-auto size-6" />
      <p className="text-secondary mt-3 text-sm">
        Search for a package to see every project running it, by version.
      </p>
      <p className="text-tertiary mt-1 text-xs">
        Only releases with an ingested SBoM appear here.
      </p>
    </div>
  )
}

function NoteButton({
  count,
  onClick,
}: {
  count: number
  onClick: () => void
}) {
  return (
    <Button
      aria-label={`Notes (${count})`}
      className={`h-5 gap-1 rounded border px-1.5 font-mono text-[10px] [&_svg]:size-2.5 ${
        count > 0
          ? 'border-action text-action bg-warning hover:bg-warning'
          : 'border-tertiary text-tertiary hover:text-secondary'
      }`}
      onClick={onClick}
      variant="ghost"
    >
      <SquarePen />
      {count > 0 ? count : ''}
    </Button>
  )
}

function OptionRow({
  active,
  ecosystem,
  id,
  meta,
  name,
  onHover,
  onSelect,
}: {
  active: boolean
  ecosystem?: string
  id: string
  meta?: string
  name: string
  onHover: () => void
  onSelect: () => void
}) {
  return (
    <Button
      aria-selected={active}
      className={`h-auto w-full justify-start gap-2.5 rounded-none px-4 py-2 text-left font-normal ${
        active ? 'bg-secondary' : ''
      }`}
      id={id}
      onClick={onSelect}
      onMouseEnter={onHover}
      role="option"
      variant="ghost"
    >
      {ecosystem && (
        <span className="bg-secondary text-secondary shrink-0 rounded px-1.5 font-mono text-[10px]">
          {ecosystem}
        </span>
      )}
      <span className="text-primary min-w-0 flex-1 truncate font-mono text-xs font-medium">
        {name}
      </span>
      {meta && (
        <span className="text-tertiary shrink-0 text-xs tabular-nums">
          {meta}
        </span>
      )}
    </Button>
  )
}

function PackageDetail({
  canWrite,
  environmentFilter,
  facets,
  orgSlug,
  pkg,
}: {
  canWrite: boolean
  environmentFilter: React.ReactNode
  facets: UsageFacets
  orgSlug: string
  pkg: ComponentUsage
}) {
  const governance = useComponentGovernance(orgSlug)
  const [notesFor, setNotesFor] = useState<ComponentUsageVersion | null>(null)
  const [advisoryFor, setAdvisoryFor] = useState<ComponentUsageVersion | null>(
    null,
  )
  const versions = useMemo(
    () => filterUsageVersions(pkg, facets),
    [pkg, facets],
  )
  // Every stat but the version count is over what the table shows, so
  // a facet narrows the numbers and the rows together. Version count
  // stays absolute: it counts what Imbi has ingested, deployed or not.
  const projects = new Set(
    versions.flatMap((v) => (v.projects ?? []).map((p) => p.id)),
  )
  const vulnerable = new Set(
    versions
      .filter((v) => v.effective_status !== null || (v.advisories ?? []).length)
      .flatMap((v) => (v.projects ?? []).map((p) => p.id)),
  )
  const filtered = !facetsAreEmpty(facets)
  // ``versions`` arrives newest-first and a facet keeps only versions
  // something still deploys, so the first row is the newest deployed
  // one the table lists. Naming a version the table no longer shows
  // would contradict the rows under it.
  const newest = filtered
    ? (versions[0]?.version ?? null)
    : pkg.newest_deployed_version

  return (
    <>
      <div className="border-tertiary bg-primary rounded-lg border p-[18px]">
        <div className="flex flex-wrap items-start justify-between gap-5">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h2 className="text-primary font-mono text-lg font-semibold">
                {pkg.name}
              </h2>
              <span className="bg-secondary text-secondary rounded px-1.5 py-0.5 font-mono text-[11px]">
                {pkg.ecosystem}
              </span>
              <ComponentStatusMenu
                disabled={!canWrite || governance.isPending}
                label="Mark this package"
                onSelect={(status) => governance.markComponent(pkg.id, status)}
                status={pkg.status}
              />
            </div>
            <div className="text-tertiary mt-1 font-mono text-xs">
              {pkg.purl_name}
            </div>
          </div>
          <div className="flex flex-wrap gap-8">
            <Stat label="Projects" value={String(projects.size)} />
            <Stat
              label="Versions"
              value={String(filtered ? versions.length : pkg.version_count)}
            />
            <Stat
              danger={vulnerable.size > 0}
              label="Vulnerable projects"
              value={String(vulnerable.size)}
            />
            <Stat label="Newest deployed" value={newest ?? '—'} />
          </div>
        </div>
      </div>

      <VersionTable
        canWrite={canWrite}
        environmentFilter={environmentFilter}
        filtered={filtered}
        governance={governance}
        onOpenAdvisory={setAdvisoryFor}
        onOpenNotes={setNotesFor}
        versions={versions}
      />

      {notesFor && (
        <ComponentNotesDialog
          canWrite={canWrite}
          componentReleaseId={notesFor.id}
          isPending={governance.isPending}
          onAddNote={(body) =>
            governance.addNote({ body, componentReleaseId: notesFor.id })
          }
          onOpenChange={(open) => !open && setNotesFor(null)}
          open
          orgSlug={orgSlug}
          purlName={pkg.purl_name}
          version={notesFor.version}
        />
      )}
      {advisoryFor && (
        <AddAdvisoryDialog
          componentReleaseId={advisoryFor.id}
          isPending={governance.isPending}
          onOpenChange={(open) => !open && setAdvisoryFor(null)}
          onRecord={({ cveId, title, url }) => {
            // Close only once it lands, so a rejected write leaves the
            // typed identifier and URL on screen next to the toast.
            void governance
              .recordAdvisory({
                componentReleaseId: advisoryFor.id,
                cveId,
                title,
                url,
              })
              .then(
                () => setAdvisoryFor(null),
                () => undefined,
              )
          }}
          open
          version={advisoryFor.version}
        />
      )}
    </>
  )
}

function PackageSearch({
  hits,
  isSearching,
  onSearch,
  onSelect,
  query,
  recent,
  search,
  setSearch,
  total,
}: {
  hits: ComponentSearchResult[]
  isSearching: boolean
  onSearch: (query: string) => void
  onSelect: (id: string) => void
  query: string
  recent: RecentPackage[]
  search: string
  setSearch: (value: string) => void
  total: number
}) {
  const [open, setOpen] = useState(false)
  // Index of the keyboard-highlighted row, -1 for none. Enter with no
  // row highlighted submits the typed term; with one, it opens it.
  const [active, setActive] = useState(-1)

  const browsing = query === ''
  const hidden = Math.max(0, total - hits.length)
  const options: Option[] = browsing
    ? recent.map((entry) => ({
        ecosystem: entry.ecosystem,
        id: entry.id,
        name: entry.purl_name,
      }))
    : hits.map((hit) => ({
        ecosystem: hit.ecosystem,
        id: hit.id,
        meta: `${plural(hit.version_count, { one: '# version', other: '# versions' })} · ${plural(hit.project_count, { one: '# project', other: '# projects' })}`,
        name: hit.purl_name,
      }))

  // A new list has no highlighted row. Keyed on the ordered ids, not
  // the count: opening a recent package moves it to the top of the
  // recents without changing how many there are, and the old index
  // would then highlight whatever slid into that slot. Reset during
  // render, not in an effect, so the stale index never commits.
  const listKey = `${query}\n${options.map((row) => row.id).join('\n')}`
  const [seenKey, setSeenKey] = useState(listKey)
  if (seenKey !== listKey) {
    setSeenKey(listKey)
    setActive(-1)
  }

  // The list is capped in height, so keep the highlighted row in view.
  useEffect(() => {
    if (active < 0) return
    document
      .getElementById(optionId(active))
      ?.scrollIntoView?.({ block: 'nearest' })
  }, [active])

  const choose = (id: string) => {
    setOpen(false)
    onSelect(id)
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setOpen(true)
      setActive((i) => Math.min(i + 1, options.length - 1))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setActive((i) => Math.max(i - 1, -1))
    } else if (e.key === 'Enter') {
      e.preventDefault()
      const row = open ? options[active] : undefined
      if (row) choose(row.id)
      else {
        onSearch(search.trim())
        setOpen(true)
      }
    } else if (e.key === 'Escape') {
      setOpen(false)
    }
  }

  return (
    // Focus is tracked on the container, not the input: tabbing from
    // the input into the option list blurs the input, and unmounting
    // the list on that blur puts the options out of keyboard reach.
    <div
      className="relative"
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false)
      }}
      onFocus={() => setOpen(true)}
    >
      <Search className="text-tertiary absolute top-1/2 left-3 size-4 -translate-y-1/2" />
      <Input
        aria-activedescendant={
          open && active >= 0 ? optionId(active) : undefined
        }
        aria-controls={LIST_ID}
        aria-expanded={open}
        aria-label="Search packages"
        className="pr-24 pl-10"
        onChange={(e) => {
          setSearch(e.target.value)
          setActive(-1)
          // Emptying the box is a request to go back to the recents
          // list, not to hold the last result set behind it.
          if (e.target.value.trim() === '') onSearch('')
        }}
        // Choosing an option closes the list but leaves the input
        // focused, so a second click on it never fires onFocus. The
        // click has to reopen the list itself.
        onClick={() => setOpen(true)}
        onKeyDown={onKeyDown}
        placeholder="Search packages, then press Enter"
        role="combobox"
        value={search}
      />
      {isSearching && (
        <span className="text-tertiary absolute top-1/2 right-3 flex -translate-y-1/2 items-center gap-1.5 text-xs">
          <Loader2 className="size-3.5 animate-spin" />
          Searching…
        </span>
      )}
      {open && (
        // Keep focus in the input so blur does not close the list before
        // a click lands. Safari does not focus a button on click, so the
        // blur's relatedTarget is null there and the container check
        // above would unmount the option under the pointer.
        <div
          className="border-tertiary bg-primary absolute z-10 mt-1 max-h-80 w-[min(48rem,calc(100vw-4rem))] overflow-y-auto rounded-lg border py-2 shadow-lg"
          id={LIST_ID}
          onMouseDown={(e) => e.preventDefault()}
          role="listbox"
        >
          <p className="text-overline text-tertiary px-4 pb-2 tracking-wide uppercase">
            {browsing
              ? 'Recently viewed'
              : isSearching
                ? 'Searching'
                : plural(total, { one: '# match', other: '# matches' })}
          </p>
          {options.map((row, i) => (
            <OptionRow
              active={active === i}
              ecosystem={row.ecosystem}
              id={optionId(i)}
              key={row.id}
              meta={row.meta}
              name={row.name}
              onHover={() => setActive(i)}
              onSelect={() => choose(row.id)}
            />
          ))}
          {isSearching && !browsing && hits.length === 0 && (
            <p className="text-tertiary flex items-center gap-2 px-4 py-4 text-xs">
              <Loader2 className="size-3.5 animate-spin" />
              Searching the package catalog…
            </p>
          )}
          {!isSearching && !browsing && hits.length === 0 && (
            <p className="text-tertiary px-4 py-4 text-xs">
              No indexed package matches that name. Only packages present in a
              deployed SBoM are searchable.
            </p>
          )}
          {browsing && search.trim() !== '' && (
            <p className="text-tertiary px-4 py-4 text-xs">
              Press Enter to search for “{search.trim()}”.
            </p>
          )}
          {browsing && search.trim() === '' && recent.length === 0 && (
            <p className="text-tertiary px-4 py-4 text-xs">
              Nothing viewed yet — type a package name to start.
            </p>
          )}
          {hidden > 0 && (
            <p className="border-tertiary text-tertiary mt-1 border-t px-4 pt-2 text-xs">
              {plural(hidden, { one: '# more match', other: '# more matches' })}{' '}
              — keep typing to narrow
            </p>
          )}
        </div>
      )}
    </div>
  )
}

/**
 * Read the recently-viewed list, discarding anything that is not a
 * usable entry.
 *
 * `JSON.parse` succeeds for any valid JSON, so an older or hand-edited
 * value could hand back a string or an object. Filtering here keeps a
 * bad localStorage entry from blanking the whole report.
 */
function readRecent(): RecentPackage[] {
  try {
    const raw = storage.getItem(RECENT_KEY)
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter(
      (entry): entry is RecentPackage =>
        typeof (entry as RecentPackage | undefined)?.id === 'string' &&
        typeof (entry as RecentPackage | undefined)?.purl_name === 'string',
    )
  } catch {
    return []
  }
}

function Stat({
  danger,
  label,
  value,
}: {
  danger?: boolean
  label: string
  value: string
}) {
  return (
    <div>
      <div className="text-overline text-tertiary tracking-wide uppercase">
        {label}
      </div>
      <div
        className={`mt-0.5 font-mono text-lg font-semibold tabular-nums ${
          danger ? 'text-danger' : 'text-primary'
        }`}
      >
        {value}
      </div>
    </div>
  )
}

function UsageSkeleton() {
  return (
    <div className="space-y-3">
      <Sk className="h-24 w-full" />
      <Sk className="h-64 w-full" />
    </div>
  )
}

// fallow-ignore-next-line complexity
function VersionRow({
  canWrite,
  expanded,
  governance,
  onOpenAdvisory,
  onOpenNotes,
  onToggle,
  version,
}: {
  canWrite: boolean
  expanded: boolean
  governance: ReturnType<typeof useComponentGovernance>
  onOpenAdvisory: (version: ComponentUsageVersion) => void
  onOpenNotes: (version: ComponentUsageVersion) => void
  onToggle: () => void
  version: ComponentUsageVersion
}) {
  const projects = version.projects ?? []
  const preview = projects.slice(0, 3).map((p) => p.name)
  return (
    <>
      <TableRow
        className="border-tertiary hover:bg-secondary/40 cursor-pointer border-t border-b-0"
        onClick={onToggle}
      >
        <TableCell className="px-[18px] py-2.5">
          <span className="text-primary font-mono text-xs font-semibold tabular-nums">
            {version.version}
          </span>
        </TableCell>
        <TableCell className="text-secondary truncate px-4 py-2.5 text-xs">
          {preview.join(', ')}
          {projects.length > preview.length &&
            `, +${projects.length - preview.length} more`}
        </TableCell>
        {/* The menu and the notes button open their own surfaces, so
            this cell must not also toggle the row underneath them. */}
        <TableCell className="px-4 py-2.5" onClick={(e) => e.stopPropagation()}>
          <span className="flex items-center gap-1.5">
            <ComponentStatusMenu
              disabled={!canWrite || governance.isPending}
              label="Mark this version"
              onSelect={(status) => governance.markVersion(version.id, status)}
              status={version.status}
            />
            <NoteButton
              count={version.note_count}
              onClick={() => onOpenNotes(version)}
            />
          </span>
          {version.status_inherited && (
            <span className="text-tertiary text-[11px]">
              inherited from package
            </span>
          )}
        </TableCell>
        <TableCell className="px-4 py-2.5" onClick={(e) => e.stopPropagation()}>
          <AdvisoryChips advisories={version.advisories ?? []} />
          {canWrite && (
            <Button
              className="text-tertiary hover:text-primary ml-1 h-auto gap-0.5 p-0 text-[11px] font-normal hover:bg-transparent [&_svg]:size-3"
              onClick={() => onOpenAdvisory(version)}
              variant="ghost"
            >
              <Plus />
              Advisory
            </Button>
          )}
        </TableCell>
        <TableCell className="px-4 py-2.5">
          <EnvironmentChips
            environments={version.environments ?? []}
            showCounts
          />
        </TableCell>
        <TableCell className="px-4 py-2.5 text-right font-mono text-xs font-semibold tabular-nums">
          {formatCount(version.project_count)}
        </TableCell>
        <TableCell className="px-[18px] py-2.5">
          <Button
            aria-expanded={expanded}
            aria-label={`Toggle projects on ${version.version}`}
            className="text-tertiary hover:text-primary size-6 hover:bg-transparent"
            onClick={(e) => {
              e.stopPropagation()
              onToggle()
            }}
            size="icon"
            variant="ghost"
          >
            <ChevronDown
              className={`transition-transform ${expanded ? 'rotate-180' : ''}`}
            />
          </Button>
        </TableCell>
      </TableRow>
      {expanded &&
        (projects.length === 0 ? (
          <TableRow className="bg-secondary/40 border-b-0">
            <TableCell
              className="text-tertiary px-[18px] py-2.5 text-xs"
              colSpan={7}
            >
              No project currently deploys this version.
            </TableCell>
          </TableRow>
        ) : (
          projects.map((project) => (
            <TableRow
              className="border-tertiary bg-secondary/40 border-t border-b-0"
              key={project.id}
            >
              <TableCell className="py-2.5 pr-4 pl-9" colSpan={2}>
                <Link
                  className="text-primary hover:text-action truncate text-xs font-medium"
                  to={`/projects/${project.id}`}
                >
                  {project.name}
                </Link>
              </TableCell>
              <TableCell
                className="text-secondary truncate px-4 py-2.5 text-xs"
                colSpan={2}
              >
                {(project.project_types ?? []).join(', ')}
                {project.team ? ` · ${project.team}` : ''}
              </TableCell>
              <TableCell
                className="text-secondary px-4 py-2.5 text-xs"
                colSpan={3}
              >
                {(project.environments ?? []).join(', ')}
              </TableCell>
            </TableRow>
          ))
        ))}
    </>
  )
}

const VERSION_SORT = {
  advisories: (v) => (v.advisories ?? []).length,
  environments: (v) => (v.environments ?? []).length,
  project_count: (v) => v.project_count,
  projects: (v) => (v.projects ?? [])[0]?.name,
  status: (v) => v.effective_status,
  version: (v) => v.version,
} satisfies Record<
  string,
  (v: ComponentUsageVersion) => null | number | string | undefined
>

type VersionKey = keyof typeof VERSION_SORT

const VERSION_COLUMNS: { className: string; key: VersionKey; label: string }[] =
  [
    {
      className: 'w-37.5 px-[18px] py-2.5 font-medium',
      key: 'version',
      label: 'Version',
    },
    {
      className: 'px-4 py-2.5 font-medium',
      key: 'projects',
      label: 'Projects deployed',
    },
    {
      className: 'w-50 px-4 py-2.5 font-medium',
      key: 'status',
      label: 'Status',
    },
    {
      className: 'w-37.5 px-4 py-2.5 font-medium',
      key: 'advisories',
      label: 'Advisories',
    },
    {
      className: 'w-55 px-4 py-2.5 font-medium',
      key: 'environments',
      label: 'Environments',
    },
    {
      className: 'w-18.5 px-4 py-2.5 text-right font-medium',
      key: 'project_count',
      label: 'Projects',
    },
  ]

function VersionTable({
  canWrite,
  environmentFilter,
  filtered,
  governance,
  onOpenAdvisory,
  onOpenNotes,
  versions,
}: {
  canWrite: boolean
  environmentFilter: React.ReactNode
  filtered: boolean
  governance: ReturnType<typeof useComponentGovernance>
  onOpenAdvisory: (version: ComponentUsageVersion) => void
  onOpenNotes: (version: ComponentUsageVersion) => void
  versions: ComponentUsageVersion[]
}) {
  const { isExpanded, toggle } = useExpandedKeys()
  // No initial key: the server sends versions newest-first.
  const sort = useSort(versions, VERSION_SORT)
  if (versions.length === 0) {
    // With no facet selected the payload passes through untouched, so
    // an empty table means the package has no ingested deployments --
    // telling that reader to clear a filter sends them after one that
    // does not exist. Packages without an SBoM land here routinely.
    return (
      <div className="border-tertiary bg-primary rounded-lg border p-11 text-center">
        <p className="text-primary text-sm font-medium">
          {filtered
            ? 'No deployed usage matches these filters'
            : 'No deployed usage recorded for this package'}
        </p>
        <p className="text-tertiary mt-1 text-xs">
          {filtered
            ? 'Clear a filter, or check whether the projects you expect have deployed since the last index.'
            : 'Check whether the projects you expect have deployed since the last index.'}
        </p>
        {/* The table header holds the only Environment filter control. */}
        {filtered && (
          <div className="mt-3 inline-flex items-center gap-1 text-xs">
            Environment {environmentFilter}
          </div>
        )}
      </div>
    )
  }
  return (
    <div className="border-tertiary bg-primary overflow-x-auto rounded-lg border">
      <Table className="min-w-260">
        <TableHeader className="bg-secondary">
          <TableRow className="text-overline text-secondary border-b-0 text-left tracking-wide uppercase hover:bg-transparent">
            {VERSION_COLUMNS.map((c) => {
              const button = (
                <SortButton column={c.key} sort={sort}>
                  {c.label}
                </SortButton>
              )
              return (
                <TableHead
                  aria-sort={sort.ariaSort(c.key)}
                  className={`text-secondary h-auto ${c.className}`}
                  key={c.key}
                >
                  {c.key === 'environments'
                    ? headerWithFilter(button, environmentFilter)
                    : button}
                </TableHead>
              )
            })}
            <TableHead className="h-auto w-11 px-[18px] py-2.5" />
          </TableRow>
        </TableHeader>
        <TableBody>
          {sort.sorted.map((version) => (
            <VersionRow
              canWrite={canWrite}
              expanded={isExpanded(version.id)}
              governance={governance}
              key={version.id}
              onOpenAdvisory={onOpenAdvisory}
              onOpenNotes={onOpenNotes}
              onToggle={() => toggle(version.id)}
              version={version}
            />
          ))}
        </TableBody>
      </Table>
    </div>
  )
}

function writeRecent(entries: RecentPackage[]): void {
  storage.setItem(RECENT_KEY, JSON.stringify(entries))
}
