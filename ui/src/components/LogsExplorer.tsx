import type { ReactNode } from 'react'
import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import { useSearchParams } from 'react-router-dom'

import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import {
  Calendar,
  ChevronRight,
  Copy,
  Download,
  RefreshCw,
  Search,
  Share2,
  X,
} from 'lucide-react'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import type { LogHistogramParams, LogSearchParams } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Sk, Swap } from '@/components/ui/skeleton'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import {
  IconTooltip,
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { useTheme } from '@/contexts/ThemeContext'
import { extractApiErrorDetail } from '@/lib/apiError'
import { deriveChipColors } from '@/lib/chip-colors'
import { formatDayField } from '@/lib/formatDate'
import { storage } from '@/lib/storage'
import { sortEnvironments } from '@/lib/utils'
import type {
  Environment,
  LogEntryResponse,
  LogHistogramBucket,
  LogResultResponse,
} from '@/types'

import { LogsRangePicker } from './LogsRangePicker'

/** One logs Integration that the explorer can search. */
export interface LogSource {
  defaultEnvironments: string[]
  id: string
  label: string
  /** How to write a native query for this source, from the plugin. */
  queryHelp?: null | string
  supportsHistogram?: boolean
}

// ── Types & Interfaces (alphabetical) ─────────────────────────────────────
type DetailTab = 'json' | 'stack' | 'table'

interface ExceptionInfo {
  message: string
  stack: string[]
  type: string
}

interface HistogramBucket {
  count: number
  DEBUG: number
  ERROR: number
  INFO: number
  t: number
  WARN: number
}

interface LogsConfig {
  baseQuery: string
  envs: string[]
  excludeSources: string
  levels: Record<string, boolean>
  range: RelativeRange
  showHistogram: boolean
  wrap: boolean
}

interface LogsExplorerProps {
  environments: Environment[]
  /**
   * Choose the environments at mount, so that the first request has
   * them. The project Logs tab does not set it.
   */
  envsAtMount?: boolean
  fetchHistogram: (
    params: LogHistogramParams,
    signal: AbortSignal,
  ) => Promise<LogHistogramBucket[]>
  fetchLogs: (
    params: LogSearchParams,
    signal: AbortSignal,
  ) => Promise<LogResultResponse>
  /** The first parts of the react-query keys, e.g. the project id. */
  queryKey: readonly string[]
  /** Send the text of the search box to the API as a native query (`q`). */
  showQuery?: boolean
  /** Show a column with the service or log group of each entry. */
  showService?: boolean
  sources: LogSource[]
  storageKey: string
}

type RelativeRange = '1d' | '1h' | '7d' | '12h' | '30d'

// ── Constants ──────────────────────────────────────────────────────────────
// Default env selection is computed from the project's own environments
// (see ``defaultEnvSlugs`` below) -- a hard-coded list would surface envs
// the project doesn't actually have. Empty here means "let the project
// drive it" on first visit; localStorage / URL params still override.
const DEFAULT_CONFIG: LogsConfig = {
  baseQuery: '',
  envs: [],
  excludeSources: '',
  levels: { DEBUG: false, ERROR: true, INFO: true, WARN: true },
  range: '1h',
  showHistogram: true,
  wrap: false,
}

const RANGES: { key: RelativeRange; label: string; ms: number }[] = [
  { key: '1h', label: '1h', ms: 60 * 60_000 },
  { key: '12h', label: '12h', ms: 12 * 60 * 60_000 },
  { key: '1d', label: '1d', ms: 24 * 60 * 60_000 },
  { key: '7d', label: '7d', ms: 7 * 24 * 60 * 60_000 },
  { key: '30d', label: '30d', ms: 30 * 24 * 60 * 60_000 },
]

// Normalise any raw log level string to one of ERROR | WARN | INFO | DEBUG.
// Unknown levels fall through to INFO so they are visible by default.
function normaliseLevel(raw: string): 'DEBUG' | 'ERROR' | 'INFO' | 'WARN' {
  switch (raw.toUpperCase()) {
    case 'ALERT':
    case 'CRIT':
    case 'CRITICAL':
    case 'EMERG':
    case 'ERR':
    case 'FATAL':
    case 'PANIC':
      return 'ERROR'
    case 'DEBUG':
      return 'DEBUG'
    case 'ERROR':
      return 'ERROR'
    case 'INFO':
      return 'INFO'
    case 'SILLY':
    case 'TRACE':
    case 'VERBOSE':
      return 'DEBUG'
    case 'WARN':
      return 'WARN'
    case 'WARNING':
      return 'WARN'
    default:
      return 'INFO'
  }
}

// Severity colours — use theme tokens so they adapt to dark mode.
const SEV_BAR_COLORS: Record<string, string> = {
  DEBUG: 'var(--text-color-tertiary)',
  ERROR: 'var(--text-color-danger)',
  INFO: 'var(--text-color-info)',
  WARN: 'var(--background-color-action)',
}

const CONTAINER_H_DEFAULT = 600 // px — initial scroll-container height
const ROW_H_COLLAPSED = 36 // px — estimated height for a collapsed log row
const VIRTUAL_OVERSCAN = 8 // rows pre-rendered above and below the viewport

// ── Export ─────────────────────────────────────────────────────────────────
export function LogsExplorer({
  environments,
  envsAtMount = false,
  fetchHistogram,
  fetchLogs,
  queryKey,
  showQuery = false,
  showService = false,
  sources,
  storageKey,
}: LogsExplorerProps) {
  const { isDarkMode } = useTheme()
  const sortedEnvironments = useMemo(
    () => sortEnvironments(environments),
    [environments],
  )
  const envChipColors = useMemo(() => {
    const out: Record<string, ReturnType<typeof deriveChipColors>> = {}
    for (const e of sortedEnvironments) {
      if (e.label_color)
        out[e.slug] = deriveChipColors(e.label_color, isDarkMode)
    }
    return out
  }, [sortedEnvironments, isDarkMode])
  const envOptions = useMemo(
    () =>
      sortedEnvironments.map((e) => ({
        color: envChipColors[e.slug],
        name: e.name,
        slug: e.slug,
      })),
    [sortedEnvironments, envChipColors],
  )
  // Sorted ascending by ``sort_order`` -- the highest sort_order is the
  // last element, used as the cold-start default selection.
  const projectEnvSlugs = useMemo(
    () => sortedEnvironments.map((e) => e.slug),
    [sortedEnvironments],
  )
  const defaultEnvSlugs = useMemo(() => {
    if (projectEnvSlugs.length === 0) return []
    return [projectEnvSlugs[projectEnvSlugs.length - 1]]
  }, [projectEnvSlugs])
  const envSlugToName = useMemo(() => {
    const out: Record<string, string> = {}
    for (const e of sortedEnvironments) out[e.slug] = e.name
    return out
  }, [sortedEnvironments])
  const [searchParams, setSearchParams] = useSearchParams()

  const [config] = useState<LogsConfig>(() => {
    try {
      const saved = storage.getItem(storageKey)
      return saved ? (JSON.parse(saved) as LogsConfig) : { ...DEFAULT_CONFIG }
    } catch {
      return { ...DEFAULT_CONFIG }
    }
  })
  // Captured at mount before any persistence effect writes to
  // ``storageKey``. The plugin-defaults effect below needs the *true*
  // first-visit signal -- reading localStorage at runtime would always
  // look like a saved config exists once the persistence effect runs.
  const [hadSavedConfig] = useState(() => !!storage.getItem(storageKey))

  const [range, setRange] = useState<RelativeRange>(() => {
    const p = searchParams.get('range')
    return (
      p && RANGES.some((r) => r.key === p) ? p : config.range
    ) as RelativeRange
  })
  const [envs, setEnvs] = useState<string[]>(() => {
    const p = searchParams.getAll('env')
    const wanted = p.length > 0 ? p : config.envs
    if (!envsAtMount) return wanted
    // Use the defaults of the linked source, else of the first source.
    const linked = searchParams.get('source')
    const startSource = sources.find((s) => s.id === linked) ?? sources[0]
    return startingEnvs(
      wanted,
      projectEnvSlugs,
      startSource?.defaultEnvironments ?? [],
      defaultEnvSlugs,
    )
  })
  // Persist the *reconciled* env list along with ``config``. Without
  // including ``envs`` in the saved payload, a stale ``staging`` that
  // gets filtered out for this render would still be rehydrated on the
  // next visit.
  useEffect(() => {
    storage.setItem(storageKey, JSON.stringify({ ...config, envs }))
  }, [config, envs, storageKey])
  // Once we know the project's actual environments, intersect the
  // selection with them and pick a project-derived default when the
  // intersection is empty. Without this, a stale ``staging`` from
  // localStorage (or the old hard-coded default) survives on projects
  // that don't have it.
  // With ``envsAtMount`` the environments are already reconciled.
  const envsReconciledRef = useRef(envsAtMount)
  useEffect(() => {
    if (envsReconciledRef.current) return
    if (projectEnvSlugs.length === 0) return
    envsReconciledRef.current = true
    const available = new Set(projectEnvSlugs)
    setEnvs((prev) => {
      const filtered = prev.filter((s) => available.has(s))
      if (filtered.length > 0) return filtered
      return defaultEnvSlugs
    })
  }, [projectEnvSlugs, defaultEnvSlugs])
  const [levels, setLevels] = useState<Record<string, boolean>>(() => {
    const p = searchParams.getAll('level')
    if (p.length > 0) {
      return {
        DEBUG: p.includes('DEBUG'),
        ERROR: p.includes('ERROR'),
        INFO: p.includes('INFO'),
        WARN: p.includes('WARN'),
      }
    }
    return config.levels
  })
  const pluginDefaultsApplied = useRef(envsAtMount)
  // A link with a bad date range uses the relative range.
  const [linkRange] = useState(() =>
    parseCustomRange(searchParams.get('start'), searchParams.get('end')),
  )
  const [customStart, setCustomStart] = useState<Date | undefined>(
    linkRange?.start,
  )
  const [customEnd, setCustomEnd] = useState<Date | undefined>(linkRange?.end)
  // Refresh sets this to the time of the refresh, so that a relative
  // range ends at that time. A time, not a count, so that a refresh
  // after a remount does not use the key of an earlier search.
  const [refreshedAt, setRefreshedAt] = useState(0)
  const [query, setQuery] = useState(() => searchParams.get('q') ?? '')
  // The native query that the API received last. It changes only on
  // Enter, so that each key press does not send a request.
  const [nativeQuery, setNativeQuery] = useState(() =>
    showQuery ? query.trim() : '',
  )
  const [fieldFilters, setFieldFilters] = useState<string[]>(() => [
    ...new Set(searchParams.getAll('filter')),
  ])
  const [datePickerOpen, setDatePickerOpen] = useState(false)
  const [expandedRows, setExpandedRows] = useState<Set<string>>(new Set())
  const [selectedBucket, setSelectedBucket] = useState<null | number>(null)
  const [source, setSource] = useState(
    () => searchParams.get('source') ?? undefined,
  )

  // Virtual scroll
  const listRef = useRef<HTMLDivElement>(null)
  // Tracks the actual rendered height of the scroll container so the
  // virtual-scroll math (visStart/visEnd) stays in sync when the panel
  // is sized via CSS calc against the viewport rather than a fixed px.
  const [containerH, setContainerH] = useState(CONTAINER_H_DEFAULT)
  useEffect(() => {
    const el = listRef.current
    if (!el) return
    const update = () => setContainerH(el.clientHeight || CONTAINER_H_DEFAULT)
    update()
    const ro = new ResizeObserver(update)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  const loadTriggerRef = useRef<HTMLDivElement>(null)
  const rowHeightCache = useRef<Map<string, number>>(new Map())
  const [listScrollTop, setListScrollTop] = useState(0)
  const [heightVersion, setHeightVersion] = useState(0)

  // A linked source that is no longer available falls back to the first.
  const activeSource = sources.some((s) => s.id === source)
    ? source
    : sources[0]?.id
  const activeLogSource = sources.find((s) => s.id === activeSource)

  // Apply plugin-level default_environments once, only when there is no
  // user-saved config in localStorage (i.e. first visit for this project).
  // Intersect with the project's actual envs -- a plugin default that
  // names ``staging`` should not surface on a project that doesn't
  // have staging.
  useEffect(() => {
    if (pluginDefaultsApplied.current) return
    if (!activeLogSource) return
    if (projectEnvSlugs.length === 0) return
    const available = new Set(projectEnvSlugs)
    const defaults = activeLogSource.defaultEnvironments.filter((s) =>
      available.has(s),
    )
    if (defaults.length === 0) return
    pluginDefaultsApplied.current = true
    if (!hadSavedConfig) setEnvs(defaults)
  }, [activeLogSource, hadSavedConfig, projectEnvSlugs])

  // Sync filter state → URL params whenever they change
  useEffect(() => {
    const next = new URLSearchParams()
    next.set('range', range)
    if (customStart) next.set('start', customStart.toISOString())
    if (customEnd) next.set('end', customEnd.toISOString())
    envs.forEach((e) => next.append('env', e))
    Object.entries(levels).forEach(([lv, on]) => {
      if (on) next.append('level', lv)
    })
    // A native query goes in the link only when it is sent, so that a
    // copied link runs the search that the table shows.
    const urlQuery = showQuery ? nativeQuery : query.trim()
    if (urlQuery) next.set('q', urlQuery)
    fieldFilters.forEach((f) => next.append('filter', f))
    if (activeSource) next.set('source', activeSource)
    setSearchParams(next, { replace: true })
  }, [
    activeSource,
    range,
    envs,
    levels,
    query,
    nativeQuery,
    showQuery,
    fieldFilters,
    customStart,
    customEnd,
    setSearchParams,
  ])

  // Stable ISO strings — only recompute when range/custom dates actually change,
  // not on every render (new Date() would produce a different string each time).
  const customStartIso = customStart?.toISOString() ?? null
  const customEndIso = customEnd?.toISOString() ?? null
  const datetimes = useMemo(
    () => rangeToDatetimes(range, customStart, customEnd),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [range, customStartIso, customEndIso, refreshedAt],
  )

  const apiFilters = useMemo(() => {
    const filters: string[] = [...fieldFilters]
    config.baseQuery
      .trim()
      .split(/\s+/)
      .forEach((tok) => {
        if (tok.includes(':')) {
          const [k, v] = tok.split(':', 2)
          filters.push(`${k}:eq:${v}`)
        }
      })
    return filters.length ? filters : undefined
  }, [fieldFilters, config.baseQuery])

  // Each search has its own pages, so a cursor never reaches another search.
  const logsKey = [
    ...queryKey,
    'logs',
    activeSource,
    nativeQuery,
    datetimes.start,
    datetimes.end,
    apiFilters,
    envs,
    refreshedAt,
  ]
  // Reset the view in the same render that changes the search.
  const searchKey = JSON.stringify(logsKey)
  const [shownSearch, setShownSearch] = useState(searchKey)
  if (shownSearch !== searchKey) {
    setShownSearch(searchKey)
    setSelectedBucket(null)
    setHeightVersion(0)
    setListScrollTop(0)
  }

  const {
    data: logPages,
    error: logError,
    failureCount,
    fetchNextPage,
    hasNextPage,
    isFetching,
    isFetchNextPageError,
    refetch,
  } = useInfiniteQuery({
    enabled: sources.length > 0 && !!activeSource,
    getNextPageParam: (last: LogResultResponse) =>
      last.next_cursor ?? undefined,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) =>
      fetchLogs(
        {
          cursor: pageParam,
          end_time: datetimes.end,
          environment: envs.length > 0 ? envs : undefined,
          filter: apiFilters,
          limit: 100,
          query: nativeQuery || undefined,
          source: activeSource,
          start_time: datetimes.start,
        },
        signal,
      ),
    queryKey: logsKey,
    // A refetch reads every loaded page again, one after another. Refresh
    // starts a new search instead.
    refetchOnMount: false,
    refetchOnReconnect: false,
    // A 400 for a native query is a mistake in the query: a retry
    // gives the same 400.
    retry: (count, err) =>
      count < 3 &&
      !(showQuery && err instanceof ApiError && err.status === 400),
    retryDelay: (attempt) => Math.min(500 * 2 ** attempt, 15_000),
    staleTime: 0,
  })

  // Reset the height cache and the DOM scroll whenever the search changes.
  useEffect(() => {
    rowHeightCache.current.clear()
    if (listRef.current) listRef.current.scrollTop = 0
  }, [searchKey])

  // Start again from the first page. The new query key fetches.
  const handleRefresh = useCallback(() => setRefreshedAt(Date.now()), [])

  const handleSearch = useCallback(() => {
    // A new native query changes the query key, which fetches.
    if (showQuery && query.trim() !== nativeQuery) setNativeQuery(query.trim())
    else handleRefresh()
  }, [handleRefresh, nativeQuery, query, showQuery])

  const handleAddFilter = useCallback((field: string, value: string) => {
    const isExclude = field.startsWith('-')
    const key = field.replace(/^-/, '')
    const filter = isExclude ? `${key}:ne:${value}` : `${key}:eq:${value}`
    setFieldFilters((prev) =>
      prev.includes(filter) ? prev : [...prev, filter],
    )
  }, [])

  const allEntries = useMemo(
    () => logPages?.pages.flatMap((p) => p.entries) ?? [],
    [logPages],
  )
  const total = logPages?.pages[0]?.total

  const excludedSources = useMemo(
    () =>
      config.excludeSources
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean),
    [config.excludeSources],
  )

  function applyClientFilters(entries: LogEntryResponse[]) {
    // The API applies a native query: do not also filter by its text.
    const q = showQuery ? '' : query.trim().toLowerCase()
    return entries.filter((e) => {
      const lv = normaliseLevel(e.level ?? 'INFO')
      if (!levels[lv]) return false
      const eenv = extractEnv(e)
      if (eenv && envs.length > 0 && !envs.includes(eenv)) return false
      const src = extractSource(e)
      if (excludedSources.some((s) => src.includes(s))) return false
      if (
        q &&
        !e.message.toLowerCase().includes(q) &&
        !src.toLowerCase().includes(q)
      )
        return false
      return true
    })
  }

  const filteredEntries = useMemo(
    () => applyClientFilters(allEntries),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [allEntries, query, levels, envs, excludedSources, showQuery],
  )

  const endMs = new Date(datetimes.end).getTime()

  // Dedicated histogram query — single API call returning pre-aggregated
  // bucket counts. Independent of the table pagination state so scrolling
  // never causes the histogram to flicker or reset.
  const {
    data: histData,
    error: histError,
    refetch: refetchHistogram,
  } = useQuery({
    enabled:
      config.showHistogram &&
      !!activeSource &&
      Boolean(activeLogSource?.supportsHistogram),
    queryFn: ({ signal }) =>
      fetchHistogram(
        {
          bucket_count: 60,
          end_time: datetimes.end,
          environment: envs.length > 0 ? envs : undefined,
          filter: apiFilters,
          query: nativeQuery || undefined,
          source: activeSource,
          start_time: datetimes.start,
        },
        signal,
      ),
    queryKey: [
      ...queryKey,
      'histogram',
      activeSource,
      nativeQuery,
      datetimes.start,
      datetimes.end,
      apiFilters,
      envs,
    ],
    staleTime: 60_000,
  })

  const buckets = useMemo(
    () =>
      (histData ?? []).map((b) => {
        const totals: Record<'DEBUG' | 'ERROR' | 'INFO' | 'WARN', number> = {
          DEBUG: 0,
          ERROR: 0,
          INFO: 0,
          WARN: 0,
        }
        for (const [raw, cnt] of Object.entries(b.levels)) {
          totals[normaliseLevel(raw)] += cnt
        }
        return { count: b.count, t: new Date(b.timestamp).getTime(), ...totals }
      }),
    [histData],
  )

  const displayEntries = useMemo(() => {
    if (selectedBucket === null || !buckets[selectedBucket])
      return filteredEntries
    const bStart = buckets[selectedBucket].t
    const bEnd = buckets[selectedBucket + 1]?.t ?? endMs
    return filteredEntries.filter((e) => {
      const ts = new Date(e.timestamp).getTime()
      return ts >= bStart && ts < bEnd
    })
  }, [filteredEntries, selectedBucket, buckets, endMs])

  const toggleRow = useCallback((id: string) => {
    setExpandedRows((prev) => {
      const next = new Set(prev)
      if (next.has(id)) {
        next.delete(id)
      } else {
        next.add(id)
      }
      return next
    })
  }, [])

  // Cumulative offset table — rebuilt when entries change or measured heights update
  const { offsets, totalH } = useMemo(() => {
    const list: Array<{ h: number; top: number }> = []
    let top = 0
    for (let i = 0; i < displayEntries.length; i++) {
      const id = `${displayEntries[i].timestamp}-${i}`
      const h = rowHeightCache.current.get(id) ?? ROW_H_COLLAPSED
      list.push({ h, top })
      top += h
    }
    return { offsets: list, totalH: top }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [displayEntries, heightVersion])

  // Binary search for visible window
  const { visEnd, visStart } = useMemo(() => {
    if (!offsets.length) return { visEnd: 0, visStart: 0 }
    const viewTop = listScrollTop
    const viewBot = listScrollTop + containerH

    // Lower bound: first row whose bottom edge is below viewTop
    let hi = offsets.length,
      lo = 0
    while (lo < hi) {
      const mid = (lo + hi) >> 1
      if (offsets[mid].top + offsets[mid].h <= viewTop) lo = mid + 1
      else hi = mid
    }
    const first = lo

    // Upper bound: one past the last row whose top is above viewBot
    hi = offsets.length
    lo = 0
    while (lo < hi) {
      const mid = (lo + hi) >> 1
      if (offsets[mid].top < viewBot) lo = mid + 1
      else hi = mid
    }

    return {
      visEnd: Math.min(offsets.length, lo + VIRTUAL_OVERSCAN),
      visStart: Math.max(0, first - VIRTUAL_OVERSCAN),
    }
  }, [offsets, listScrollTop, containerH])

  const topPad = offsets[visStart]?.top ?? 0
  const botPad = Math.max(
    0,
    totalH -
      (offsets[visEnd - 1]
        ? offsets[visEnd - 1].top + offsets[visEnd - 1].h
        : 0),
  )

  const handleRowHeight = useCallback((id: string, h: number) => {
    if (rowHeightCache.current.get(id) !== h) {
      rowHeightCache.current.set(id, h)
      setHeightVersion((v) => v + 1)
    }
  }, [])

  // Auto-load next page when the scroll sentinel enters the viewport. A
  // failed page waits for Try again.
  useEffect(() => {
    const el = loadTriggerRef.current
    if (!el || !hasNextPage || isFetchNextPageError) return
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting && !isFetching) void fetchNextPage()
      },
      { root: listRef.current, rootMargin: '200px' },
    )
    observer.observe(el)
    return () => observer.disconnect()
  }, [fetchNextPage, hasNextPage, isFetching, isFetchNextPageError])

  return (
    <div className="space-y-3">
      {/* Source picker */}
      {sources.length > 1 && (
        <div className="flex items-center gap-2">
          <span className="text-tertiary text-xs">Source:</span>
          {sources.map((s) => (
            <Button
              aria-pressed={activeSource === s.id}
              className={`h-auto rounded border px-2.5 py-1 text-xs font-normal transition-colors ${
                activeSource === s.id
                  ? 'border-action bg-amber-bg text-amber-text'
                  : 'border-secondary text-secondary hover:border-primary hover:text-primary'
              }`}
              key={s.id}
              onClick={() => setSource(s.id)}
              variant="ghost"
            >
              {s.label}
            </Button>
          ))}
        </div>
      )}

      {/* Query bar */}
      <div className="bg-tertiary flex flex-wrap items-center gap-2 rounded-lg border px-3 py-2.5">
        {/* Search box */}
        <div className="bg-primary focus-within:border-action focus-within:ring-action/20 flex min-w-48 flex-1 items-center gap-2 rounded border px-2.5 py-1.5 focus-within:ring-1">
          <Search className="text-tertiary" size={13} />
          <Input
            aria-label="Search logs"
            className="text-primary h-auto flex-1 rounded-none border-0 bg-transparent p-0 font-mono text-xs focus-visible:ring-0 focus-visible:ring-offset-0"
            keepLeadingSpace
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') handleSearch()
            }}
            placeholder={
              showQuery
                ? 'Native query · press Enter to search'
                : 'Search · field:value, -exclude, quoted phrases'
            }
            value={query}
          />
          {query && (
            <Button
              aria-label="Clear search"
              className="text-tertiary hover:text-primary size-4 [&_svg]:size-2.5"
              onClick={() => {
                setQuery('')
                if (showQuery) setNativeQuery('')
              }}
              size="icon"
              variant="ghost"
            >
              <X />
            </Button>
          )}
        </div>

        {/* Range presets */}
        <SegmentedControl
          ariaLabel="Time range"
          className="bg-primary"
          onValueChange={(v) => {
            setRange(v as RelativeRange)
            setCustomStart(undefined)
            setCustomEnd(undefined)
          }}
          value={customStart ? '' : range}
        >
          {RANGES.map((r) => (
            <SegmentedControlItem
              className="font-mono"
              key={r.key}
              value={r.key}
            >
              {r.label}
            </SegmentedControlItem>
          ))}
        </SegmentedControl>

        {/* Date picker */}
        <Popover onOpenChange={setDatePickerOpen} open={datePickerOpen}>
          <PopoverTrigger asChild>
            <Button
              className={`bg-primary text-primary hover:border-primary h-auto gap-1.5 rounded px-2.5 py-1.5 font-mono text-xs font-normal ${datePickerOpen ? 'ring-action/20 border-action ring-1' : ''}`}
              variant="outline"
            >
              <Calendar className="text-tertiary" size={12} />
              {customStart && customEnd
                ? fmtRangeLabel(
                    customStart.toISOString(),
                    customEnd.toISOString(),
                  )
                : fmtRangeLabel(datetimes.start, datetimes.end)}
            </Button>
          </PopoverTrigger>
          <PopoverContent align="start" className="w-auto p-0">
            <LogsRangePicker
              end={new Date(datetimes.end)}
              onApply={(from, to) => {
                setCustomStart(from)
                setCustomEnd(to)
                setDatePickerOpen(false)
              }}
              onCancel={() => setDatePickerOpen(false)}
              start={new Date(datetimes.start)}
            />
          </PopoverContent>
        </Popover>

        {/* Visual gap between date and env groups */}
        <div aria-hidden className="bg-tertiary ml-3 h-5 w-px opacity-50" />

        {/* Env toggles — same pattern as the level toggles below, ordered
            by sort_order and colored from each Environment's label_color. */}
        <div className="flex items-center gap-1">
          {envOptions.map((opt) => {
            const active = envs.includes(opt.slug)
            const c = opt.color
            const activeStyle: React.CSSProperties | undefined =
              active && c
                ? {
                    backgroundColor: c.bg,
                    borderColor: c.border,
                    color: c.fg,
                  }
                : undefined
            return (
              <Button
                aria-pressed={active}
                className={`h-auto rounded border px-2 py-1 font-mono text-[10px] font-normal transition-colors ${
                  active && !c
                    ? 'border-secondary bg-secondary text-primary'
                    : !active
                      ? 'border-tertiary text-tertiary opacity-50'
                      : ''
                }`}
                key={opt.slug}
                onClick={() =>
                  setEnvs(
                    envs.includes(opt.slug)
                      ? envs.filter((x) => x !== opt.slug)
                      : [...envs, opt.slug],
                  )
                }
                style={activeStyle}
                variant="ghost"
              >
                {opt.name}
              </Button>
            )
          })}
        </div>

        {/* Visual gap between env and severity groups */}
        <div aria-hidden className="bg-tertiary ml-3 h-5 w-px opacity-50" />

        {/* Level toggles */}
        <div className="flex items-center gap-1">
          {['ERROR', 'WARN', 'INFO', 'DEBUG'].map((lv) => (
            <Button
              aria-pressed={!!levels[lv]}
              className={`h-auto rounded border px-2 py-1 font-mono text-[10px] font-normal transition-colors ${
                levels[lv]
                  ? lv === 'ERROR'
                    ? 'border-danger bg-danger text-danger'
                    : lv === 'WARN'
                      ? 'border-warning bg-warning text-warning'
                      : lv === 'INFO'
                        ? 'border-info bg-info text-info'
                        : 'border-secondary bg-secondary text-tertiary'
                  : 'border-tertiary text-tertiary opacity-50'
              }`}
              key={lv}
              onClick={() => setLevels({ ...levels, [lv]: !levels[lv] })}
              variant="ghost"
            >
              {lv}
            </Button>
          ))}
        </div>

        {/* Visual gap between level toggles and the action icons */}
        <div aria-hidden className="bg-tertiary ml-3 h-5 w-px opacity-50" />

        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                aria-label="Refresh"
                className="bg-primary hover:border-primary hover:text-primary size-7 border [&_svg]:size-3"
                disabled={isFetching}
                onClick={handleRefresh}
                size="icon"
                variant="ghost"
              >
                <RefreshCw className={isFetching ? 'animate-spin' : ''} />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Refresh</TooltipContent>
          </Tooltip>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                aria-label="Copy link"
                className="bg-primary hover:border-primary hover:text-primary size-7 border [&_svg]:size-3"
                onClick={() => {
                  void navigator.clipboard
                    .writeText(window.location.href)
                    .then(() => {
                      toast.success('Link copied to clipboard')
                    })
                }}
                size="icon"
                variant="ghost"
              >
                <Share2 />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Copy link</TooltipContent>
          </Tooltip>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                aria-label="Export"
                className="bg-primary hover:border-primary hover:text-primary size-7 border [&_svg]:size-3"
                disabled
                size="icon"
                variant="ghost"
              >
                <Download />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Export coming soon</TooltipContent>
          </Tooltip>
        </TooltipProvider>
      </div>

      {showQuery && activeLogSource?.queryHelp && (
        <p className="text-tertiary px-1 text-xs">
          {activeLogSource.queryHelp}
        </p>
      )}

      {/* Active field filters */}
      {fieldFilters.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {fieldFilters.map((f) => (
            <span
              className="bg-tertiary text-secondary flex items-center gap-1 rounded-full border px-2 py-0.5 font-mono text-[11px]"
              key={f}
            >
              {f}
              <Button
                aria-label={`Remove ${f}`}
                className="text-tertiary hover:text-primary size-4 [&_svg]:size-2.5"
                onClick={() =>
                  setFieldFilters((prev) => prev.filter((cur) => cur !== f))
                }
                size="icon"
                variant="ghost"
              >
                <X />
              </Button>
            </span>
          ))}
          <Button
            className="text-tertiary hover:text-secondary h-auto p-0 text-[11px] font-normal hover:bg-transparent"
            onClick={() => setFieldFilters([])}
            variant="ghost"
          >
            Clear all
          </Button>
        </div>
      )}

      {/* Histogram — only render when the active log plugin advertises
          time-bucket aggregation. CloudWatch Logs Insights, for example,
          can do it via `stats count(*) by bin(...)` but the AWS plugin
          doesn't yet implement it, so we hide the strip rather than
          showing an empty chart. */}
      {config.showHistogram && activeLogSource?.supportsHistogram && (
        <Swap
          className="space-y-2"
          ready={histData !== undefined || !!histError}
          skeleton={<HistogramSkeleton />}
        >
          {/* A failed refetch keeps the cached data, so show the notice
              above the old chart. */}
          {histError && (
            <RetryNotice
              className="bg-tertiary rounded-md border p-3"
              message="The histogram did not load."
              onRetry={() => void refetchHistogram()}
            />
          )}
          {histData !== undefined && (
            <Histogram
              buckets={buckets}
              levels={levels}
              onBucketSelect={setSelectedBucket}
              selectedBucket={selectedBucket}
              total={total ?? buckets.reduce((s, b) => s + b.count, 0)}
            />
          )}
        </Swap>
      )}

      {/* Log table */}
      <div className="bg-primary overflow-hidden rounded-lg border">
        <div
          className="bg-secondary text-tertiary grid gap-2.5 border-b px-3 py-2 font-mono text-[11px] tracking-widest uppercase"
          style={{ gridTemplateColumns: gridColumns(showService) }}
        >
          <div />
          <div>Time (UTC)</div>
          <div className="text-center">Environment</div>
          <div className="text-center">Level</div>
          {showService && <div>Service</div>}
          <div>Message</div>
        </div>

        <div
          className="overflow-y-auto"
          onScroll={(e) => setListScrollTop(e.currentTarget.scrollTop)}
          ref={listRef}
          style={{
            height:
              config.showHistogram && activeLogSource?.supportsHistogram
                ? 'calc(100dvh - 680px)'
                : 'calc(100dvh - 500px)',
            minHeight: '320px',
          }}
        >
          {isFetching && failureCount > 0 && displayEntries.length === 0 ? (
            <LogTableSkeleton rows={4} showService={showService} />
          ) : isFetching && displayEntries.length === 0 ? (
            <LogTableSkeleton showService={showService} />
          ) : logError && displayEntries.length === 0 ? (
            <RetryNotice
              className="flex-col py-10 text-center"
              message={
                <>
                  <div className="text-danger mb-1 text-sm font-medium">
                    Failed to load logs
                  </div>
                  <div className="text-tertiary font-mono text-xs">
                    {showQuery
                      ? extractApiErrorDetail(logError)
                      : logError instanceof Error
                        ? logError.message
                        : 'An unexpected error occurred'}
                  </div>
                </>
              }
              onRetry={() =>
                void (isFetchNextPageError ? fetchNextPage() : refetch())
              }
            />
          ) : displayEntries.length === 0 && !hasNextPage ? (
            <div className="py-10 text-center">
              <div className="text-secondary mb-1 text-sm font-medium">
                No matching log entries
              </div>
              <div className="text-tertiary text-xs">
                Try widening the time range or removing filters.
              </div>
            </div>
          ) : (
            <>
              <div style={{ height: topPad }} />
              {displayEntries.slice(visStart, visEnd).map((entry, ii) => {
                const i = visStart + ii
                const rowId = `${entry.timestamp}-${i}`
                return (
                  <LogRow
                    entry={entry}
                    envChipColors={envChipColors}
                    envNames={envSlugToName}
                    expanded={expandedRows.has(rowId)}
                    key={rowId}
                    onAddFilter={handleAddFilter}
                    onHeightChange={(h) => handleRowHeight(rowId, h)}
                    onToggle={() => toggleRow(rowId)}
                    query={query}
                    showService={showService}
                    wrap={config.wrap}
                  />
                )
              })}
              <div style={{ height: botPad }} />
              {isFetchNextPageError && !isFetching && (
                <RetryNotice
                  className="py-3"
                  message="The next page did not load."
                  onRetry={() => void fetchNextPage()}
                />
              )}
              {hasNextPage && (
                <div ref={loadTriggerRef}>
                  {isFetching && (
                    <LogTableSkeleton rows={3} showService={showService} />
                  )}
                </div>
              )}
            </>
          )}
        </div>

        <div className="bg-secondary text-tertiary flex items-center justify-between border-t px-3 py-2 font-mono text-[11px]">
          <span>
            {filteredEntries.length.toLocaleString()} entries
            {total != null && ` · ${total.toLocaleString()} total`}
          </span>
          {isFetching && <span className="text-tertiary">Loading…</span>}
        </div>
      </div>
    </div>
  )
}

/**
 * The explorer while its sources and environments load: the query bar,
 * the histogram strip and the log table.
 */
export function LogsExplorerSkeleton() {
  return (
    <div aria-busy className="space-y-3">
      <div className="bg-tertiary rounded-lg border px-3 py-2.5">
        <Sk h={30} r={4} />
      </div>
      <HistogramSkeleton />
      <div className="bg-primary overflow-hidden rounded-lg border">
        <div className="bg-secondary border-b px-3 py-2">
          <Sk line w={240} />
        </div>
        <LogTableSkeleton showService />
      </div>
    </div>
  )
}

// ── Internal helpers & components ──────────────────────────────────────────

/** The empty state of a Logs view that cannot search. */
export function LogsUnavailable({
  body,
  title,
}: {
  body: string
  title: string
}) {
  return (
    <div className="bg-primary rounded-lg border px-6 py-12 text-center">
      <div className="text-primary mb-2 text-sm font-medium">{title}</div>
      <p className="text-tertiary text-xs">{body}</p>
    </div>
  )
}

function extractEnv(entry: LogEntryResponse): string {
  const r = entry.raw
  return (r?.environment ?? r?.env ?? '') as string
}

function extractException(entry: LogEntryResponse): ExceptionInfo | null {
  const r = entry.raw
  if (r?.exception && typeof r.exception === 'object') {
    const e = r.exception as Record<string, unknown>
    return {
      message: (e.message ?? e.msg ?? '') as string,
      stack: Array.isArray(e.stack) ? (e.stack as string[]) : [],
      type: (e.type ?? e.class ?? 'Exception') as string,
    }
  }
  if (typeof r?.stack_trace === 'string') {
    return {
      message: entry.message,
      stack: (r.stack_trace as string).split('\n').filter(Boolean),
      type: 'Exception',
    }
  }
  return null
}

// Only a string or a number is a source: an object (e.g. a Logz.io
// ``source``) cannot render as text, so the next field is used.
function extractSource(entry: LogEntryResponse): string {
  const r = entry.raw
  for (const v of [r?.source, r?.logger, r?.module, r?.service]) {
    if (typeof v === 'string') return v
    if (typeof v === 'number') return String(v)
  }
  return ''
}

function fmtBucketInterval(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)}s`
  const minutes = seconds / 60
  if (minutes < 60) return `${Math.round(minutes)}m`
  return `${Math.round(minutes / 60)}h`
}

function fmtRangeLabel(start: string, end: string): string {
  const day = (d: Date) =>
    formatDayField(
      new Date(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()),
    )
  const time = (d: Date) =>
    `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`
  const s = new Date(start)
  const e = new Date(end)
  const to = day(s) === day(e) ? time(e) : `${day(e)} ${time(e)}`
  return `${day(s)} ${time(s)} - ${to} UTC`
}

function fmtTimestamp(ts: string) {
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return {
    date: d.toUTCString().slice(5, 11),
    hms: `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`,
    ms: String(d.getUTCMilliseconds()).padStart(3, '0'),
  }
}

function gridColumns(showService: boolean): string {
  return showService
    ? '16px 164px 96px 58px 160px minmax(0,1fr)'
    : '16px 164px 96px 58px minmax(0,1fr)'
}

function HighlightedText({ query, text }: { query: string; text: string }) {
  if (!query.trim()) return <>{text}</>
  const term = query
    .trim()
    .split(/\s+/)
    .find((t) => !t.includes(':') && t.length >= 2)
  if (!term) return <>{text}</>
  const parts: (ReactNode | string)[] = []
  let i = 0
  const lc = text.toLowerCase()
  const lt = term.toLowerCase()
  while (i < text.length) {
    const idx = lc.indexOf(lt, i)
    if (idx < 0) {
      parts.push(text.slice(i))
      break
    }
    if (idx > i) parts.push(text.slice(i, idx))
    parts.push(
      <mark className="bg-warning text-primary rounded-sm px-px" key={idx}>
        {text.slice(idx, idx + term.length)}
      </mark>,
    )
    i = idx + term.length
  }
  return <>{parts}</>
}

function Histogram({
  buckets,
  levels,
  onBucketSelect,
  selectedBucket,
  total,
}: {
  buckets: HistogramBucket[]
  levels: Record<string, boolean>
  onBucketSelect: (i: null | number) => void
  selectedBucket: null | number
  total: null | number
}) {
  const BAR_H = 60
  const n = buckets.length
  // ``activeSum`` is the height-driving total for each bucket. Prefer the
  // sum of the level toggles the user has on; fall back to ``b.count``
  // when this bucket has no per-level breakdown (e.g. Postgres logs in
  // CloudWatch have no structured ``level`` field, so the per-level
  // Insights query returns nothing — but the totals query still
  // populates ``b.count``). The fallback is evaluated per bucket so a
  // mixed response (some buckets with level data, others count-only)
  // still renders every bar at the right height.
  const activeSum = (b: HistogramBucket) =>
    (['ERROR', 'WARN', 'INFO', 'DEBUG'] as const).some((lv) => b[lv] > 0)
      ? (['ERROR', 'WARN', 'INFO', 'DEBUG'] as const).reduce(
          (s, lv) => s + (levels[lv] ? b[lv] : 0),
          0,
        )
      : b.count
  const max = Math.max(1, ...buckets.map(activeSum))

  // 5 evenly-spaced axis ticks that work for any bucket count
  const axisIndices =
    n <= 1
      ? [0]
      : [
          0,
          Math.round(n * 0.25),
          Math.round(n * 0.5),
          Math.round(n * 0.75),
          n - 1,
        ]

  // Show date prefix on labels when the range spans more than one calendar day
  const firstMs = buckets[0]?.t ?? 0
  const lastMs = buckets[n - 1]?.t ?? 0
  const spansMultipleDays =
    n > 1 &&
    new Date(firstMs).toUTCString().slice(0, 16) !==
      new Date(lastMs).toUTCString().slice(0, 16)

  const fmtAxisLabel = (ms: number): string => {
    const d = new Date(ms)
    const hhmm = `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`
    if (spansMultipleDays) {
      // e.g. "28 Apr\n00:26"
      return `${d.toUTCString().slice(5, 11)}\n${hhmm}`
    }
    return hhmm
  }

  const intervalSec =
    n > 1 && buckets[1]?.t != null && buckets[0]?.t != null
      ? (buckets[1].t - buckets[0].t) / 1000
      : 0

  return (
    <div className="bg-tertiary rounded-md border p-3">
      <div className="mb-2 flex items-baseline justify-between">
        <div className="flex items-baseline gap-2">
          <span className="text-primary font-mono text-sm font-medium">
            {(total ?? 0).toLocaleString()}
          </span>
          <span className="text-tertiary text-xs">events</span>
        </div>
        <div className="text-tertiary font-mono text-xs">
          {intervalSec > 0 ? `events / ${fmtBucketInterval(intervalSec)}` : ''}
        </div>
      </div>
      {/* Bars: each column is an absolutely-sized div so heights render correctly */}
      <div
        style={{
          alignItems: 'flex-end',
          display: 'flex',
          gap: '1px',
          height: `${BAR_H + 4}px`,
        }}
      >
        {buckets.map((b, i) => {
          const sum = activeSum(b)
          const colH =
            sum > 0 ? Math.max(2, Math.round((sum / max) * BAR_H)) : 2
          const hasLevelData = (
            ['ERROR', 'WARN', 'INFO', 'DEBUG'] as const
          ).some((lv) => levels[lv] && b[lv] > 0)
          const label = `${new Date(b.t).toUTCString().slice(5, 22)} · ${b.count.toLocaleString()} events`
          return (
            <IconTooltip key={i} label={label}>
              <Button
                aria-label={label}
                aria-pressed={selectedBucket === i}
                className="focus-visible:ring-action h-auto min-w-0 items-stretch justify-start gap-0 rounded-none p-0 outline-none hover:bg-transparent focus-visible:ring-1 focus-visible:ring-offset-0"
                onClick={() => onBucketSelect(selectedBucket === i ? null : i)}
                style={{
                  cursor: 'crosshair',
                  display: 'flex',
                  flex: '1 1 0%',
                  flexDirection: 'column-reverse',
                  height: `${colH}px`,
                  opacity:
                    selectedBucket !== null && selectedBucket !== i ? 0.4 : 1,
                  transition: 'opacity 150ms',
                }}
                variant="ghost"
              >
                {sum === 0 ? (
                  <div
                    style={{
                      background: 'var(--background-color-secondary)',
                      flex: 1,
                    }}
                  />
                ) : !hasLevelData ? (
                  <div
                    style={{ background: SEV_BAR_COLORS['INFO'], flex: 1 }}
                  />
                ) : (
                  (['ERROR', 'WARN', 'INFO', 'DEBUG'] as const).map((lv) => {
                    if (!levels[lv] || !b[lv] || !sum) return null
                    const segH = Math.max(1, Math.round((b[lv] / sum) * colH))
                    return (
                      <div
                        key={lv}
                        style={{
                          background: SEV_BAR_COLORS[lv],
                          flexShrink: 0,
                          height: `${segH}px`,
                          width: '100%',
                        }}
                      />
                    )
                  })
                )}
              </Button>
            </IconTooltip>
          )
        })}
      </div>
      <div
        className="relative mt-1 border-t pt-1"
        style={{ height: spansMultipleDays ? '28px' : '16px' }}
      >
        {axisIndices.map((idx, pos) => {
          const ms = buckets[idx]?.t ?? 0
          const pct = n <= 1 ? 0 : (idx / (n - 1)) * 100
          const label = fmtAxisLabel(ms)
          return (
            <span
              className={`text-tertiary absolute top-1 font-mono text-[10px] leading-tight ${
                pos === 0
                  ? '-translate-x-0'
                  : pos === axisIndices.length - 1
                    ? '-translate-x-full'
                    : '-translate-x-1/2'
              }`}
              key={idx}
              style={{ left: `${pct}%`, whiteSpace: 'pre' }}
            >
              {label}
            </span>
          )
        })}
      </div>
    </div>
  )
}

// Footprint-matched skeleton for the histogram strip: the events/header
// row above a band of 60 thin bars at varied heights, sized to the live
// chart's 60px bar area. Purely presentational.
function HistogramSkeleton() {
  return (
    <div className="bg-tertiary rounded-md border p-3">
      <div className="mb-2 flex items-baseline justify-between">
        <Sk line w={72} />
        <Sk line w={96} />
      </div>
      <div
        style={{
          alignItems: 'flex-end',
          display: 'flex',
          gap: '1px',
          height: '64px',
        }}
      >
        {Array.from({ length: 60 }, (_, i) => (
          // Deterministic pseudo-random heights so bars read as a chart.
          <Sk
            h={8 + ((i * 37) % 52)}
            key={i}
            r={1}
            style={{ flex: '1 1 0%' }}
            w="auto"
          />
        ))}
      </div>
      <div className="mt-1 border-t pt-1" style={{ height: '16px' }} />
    </div>
  )
}

function JsonPretty({ value }: { value: unknown }) {
  const json = JSON.stringify(value, null, 2)
  const tokens: (ReactNode | string)[] = []
  const re =
    /("(?:\\.|[^"\\])*")(\s*:)?|(\b(?:true|false|null)\b)|(-?\d+\.?\d*)/g
  let last = 0
  let idx = 0
  let m: null | RegExpExecArray
  while ((m = re.exec(json)) !== null) {
    if (m.index > last) tokens.push(json.slice(last, m.index))
    if (m[1] && m[2]) {
      tokens.push(
        <span className="text-accent" key={idx++}>
          {m[1]}
        </span>,
      )
      tokens.push(m[2])
    } else if (m[1]) {
      tokens.push(
        <span className="text-success" key={idx++}>
          {m[1]}
        </span>,
      )
    } else if (m[3]) {
      tokens.push(
        <span className="text-warning" key={idx++}>
          {m[3]}
        </span>,
      )
    } else if (m[4]) {
      tokens.push(
        <span className="text-info" key={idx++}>
          {m[4]}
        </span>,
      )
    }
    last = re.lastIndex
  }
  if (last < json.length) tokens.push(json.slice(last))
  return (
    <pre className="bg-secondary text-primary overflow-x-auto rounded p-3 font-mono text-xs leading-relaxed">
      {tokens}
    </pre>
  )
}

function LogRow({
  entry,
  envChipColors,
  envNames,
  expanded,
  onAddFilter,
  onHeightChange,
  onToggle,
  query,
  showService,
  wrap,
}: {
  entry: LogEntryResponse
  envChipColors: Record<string, ReturnType<typeof deriveChipColors>>
  envNames: Record<string, string>
  expanded: boolean
  onAddFilter: (field: string, value: string) => void
  onHeightChange?: (h: number) => void
  onToggle: () => void
  query: string
  showService: boolean
  wrap: boolean
}) {
  const rowRef = useRef<HTMLDivElement>(null)
  const [detailTab, setDetailTab] = useState<DetailTab>('table')
  const t = fmtTimestamp(entry.timestamp)
  const source = extractSource(entry)
  const exception = extractException(entry)

  useLayoutEffect(() => {
    if (rowRef.current && onHeightChange) {
      onHeightChange(rowRef.current.offsetHeight)
    }
  }, [expanded, onHeightChange])

  const rawFields = useMemo(() => {
    const reserved = new Set([
      '@timestamp',
      'env',
      'environment',
      'exception',
      'level',
      'logger',
      'message',
      'module',
      'msg',
      'service',
      'source',
      'stack_trace',
      'timestamp',
    ])
    return Object.entries(entry.raw ?? {}).filter(([k]) => !reserved.has(k))
  }, [entry.raw])

  return (
    <div
      className={`border-tertiary border-b last:border-0 ${expanded ? 'bg-secondary' : 'hover:bg-tertiary'} cursor-pointer`}
      onClick={onToggle}
      ref={rowRef}
    >
      <div
        className="grid items-start gap-2.5 px-3 py-2"
        style={{ gridTemplateColumns: gridColumns(showService) }}
      >
        <Button
          aria-expanded={expanded}
          aria-label={expanded ? 'Hide details' : 'Show details'}
          className="focus-visible:ring-action mt-0.5 h-auto justify-start rounded-sm p-0 outline-none hover:bg-transparent focus-visible:ring-1 focus-visible:ring-offset-0 [&_svg]:size-3"
          onClick={(e) => {
            e.stopPropagation()
            onToggle()
          }}
          variant="ghost"
        >
          <ChevronRight
            className={`text-tertiary transition-transform duration-100 ${expanded ? 'text-primary rotate-90' : ''}`}
            size={12}
          />
        </Button>
        <div className="text-secondary font-mono text-xs tabular-nums">
          {t.date} {t.hms}
          <span className="text-tertiary">.{t.ms}</span>
        </div>
        <div className="flex min-w-0 justify-center">
          {(() => {
            const slug = extractEnv(entry)
            if (!slug) return null
            const c = envChipColors[slug]
            return (
              <IconTooltip label={envNames[slug] ?? slug}>
                <span
                  className="inline-flex h-5 max-w-full items-center overflow-hidden rounded px-1.5 font-mono text-[10px] font-medium text-ellipsis whitespace-nowrap"
                  style={
                    c
                      ? {
                          backgroundColor: c.bg,
                          color: c.fg,
                        }
                      : undefined
                  }
                >
                  {envNames[slug] ?? slug}
                </span>
              </IconTooltip>
            )
          })()}
        </div>
        <div className="flex justify-center">
          <SevBadge level={entry.level} />
        </div>
        {showService &&
          (entry.service ? (
            <IconTooltip label={entry.service}>
              <div className="text-secondary min-w-0 truncate font-mono text-xs">
                {entry.service}
              </div>
            </IconTooltip>
          ) : (
            <div />
          ))}
        <div
          className={`text-primary min-w-0 font-mono text-xs ${wrap ? 'break-all' : 'overflow-hidden text-ellipsis whitespace-nowrap'}`}
        >
          {source && <span className="text-tertiary mr-2">{source}</span>}
          <HighlightedText query={query} text={entry.message} />
        </div>
      </div>

      {expanded && (
        <div
          className="border-tertiary bg-primary border-t px-3 pt-2 pb-3"
          onClick={(e) => e.stopPropagation()}
        >
          <div className="border-tertiary mb-3 flex items-center border-b">
            <Tabs
              onValueChange={(v) => setDetailTab(v as DetailTab)}
              value={detailTab}
            >
              <TabsList className="h-auto border-0 bg-transparent p-0">
                <TabsTrigger
                  className="text-tertiary hover:text-secondary aria-selected:text-primary px-0 pt-1 pr-4 pb-2 text-xs aria-selected:font-medium"
                  value="table"
                >
                  Table
                </TabsTrigger>
                <TabsTrigger
                  className="text-tertiary hover:text-secondary aria-selected:text-primary px-0 pt-1 pr-4 pb-2 text-xs aria-selected:font-medium"
                  value="json"
                >
                  JSON
                </TabsTrigger>
                {exception && (
                  <TabsTrigger
                    className="text-tertiary hover:text-secondary aria-selected:text-primary px-0 pt-1 pr-4 pb-2 text-xs aria-selected:font-medium"
                    value="stack"
                  >
                    Stack trace
                  </TabsTrigger>
                )}
              </TabsList>
            </Tabs>
            <div className="flex-1" />
            <Button
              className="text-tertiary hover:text-secondary h-auto gap-1 px-0 pt-1 pb-2 text-xs font-normal hover:bg-transparent [&_svg]:size-2.5"
              onClick={() =>
                navigator.clipboard.writeText(
                  `${entry.timestamp} ${source} ${entry.message}`,
                )
              }
              variant="ghost"
            >
              <Copy size={10} /> Copy
            </Button>
          </div>

          {detailTab === 'table' && (
            <div
              className="grid gap-y-0.5"
              style={{ gridTemplateColumns: 'max-content 1fr' }}
            >
              {[
                ['@timestamp', new Date(entry.timestamp).toISOString()],
                ['level', entry.level ?? ''],
                ...(source ? [['source', source]] : []),
                ...(extractEnv(entry)
                  ? [['environment', extractEnv(entry)]]
                  : []),
                ...rawFields.map(([k, v]) => [
                  k,
                  typeof v === 'object' ? JSON.stringify(v) : String(v ?? ''),
                ]),
              ].map(([k, v], rowIdx) => (
                <Fragment key={`row-${rowIdx}`}>
                  <div
                    className="text-tertiary pr-4 font-mono text-[11px]"
                    style={{ paddingBottom: '3px', paddingTop: '3px' }}
                  >
                    {k}
                  </div>
                  <div
                    className="group text-primary flex min-w-0 items-center gap-1.5 font-mono text-[11px]"
                    style={{ paddingBottom: '3px', paddingTop: '3px' }}
                  >
                    <span className="min-w-0 break-all">{v}</span>
                    <span className="flex gap-0.5 opacity-0 group-hover:opacity-100">
                      <IconTooltip label="Filter for value">
                        <Button
                          aria-label="Filter for value"
                          className="border-secondary text-secondary hover:border-action hover:text-primary h-auto rounded px-1 py-px font-mono text-[10px] hover:bg-transparent"
                          onClick={() => onAddFilter(k as string, v as string)}
                          variant="outline"
                        >
                          +
                        </Button>
                      </IconTooltip>
                      <IconTooltip label="Filter out value">
                        <Button
                          aria-label="Filter out value"
                          className="border-secondary text-secondary hover:border-danger hover:text-danger h-auto rounded px-1 py-px font-mono text-[10px] hover:bg-transparent"
                          onClick={() =>
                            onAddFilter(`-${k as string}`, v as string)
                          }
                          variant="outline"
                        >
                          −
                        </Button>
                      </IconTooltip>
                      <IconTooltip label="Copy value">
                        <Button
                          aria-label="Copy value"
                          className="border-secondary text-secondary hover:text-primary h-auto rounded px-1 py-px font-mono text-[10px] hover:bg-transparent"
                          onClick={() =>
                            navigator.clipboard.writeText(v as string)
                          }
                          variant="outline"
                        >
                          <Copy size={8} />
                        </Button>
                      </IconTooltip>
                    </span>
                  </div>
                </Fragment>
              ))}
            </div>
          )}

          {detailTab === 'json' && (
            <JsonPretty
              value={{
                '@timestamp': new Date(entry.timestamp).toISOString(),
                environment: extractEnv(entry) || undefined,
                level: entry.level,
                message: entry.message,
                source: source || undefined,
                ...Object.fromEntries(rawFields),
              }}
            />
          )}

          {detailTab === 'stack' && exception && (
            <div className="bg-secondary rounded p-3 font-mono text-xs leading-relaxed">
              <div className="text-danger mb-2 font-semibold">
                {exception.type}: {exception.message}
              </div>
              {exception.stack.map((line, lineIdx) => (
                <div
                  className={
                    lineIdx % 2 === 0 ? 'text-secondary' : 'text-tertiary'
                  }
                  key={lineIdx}
                >
                  {line}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// Footprint-matched skeleton for the log table body: rows on the same
// 5-column grid (chevron · time · env chip · level chip · message) as
// `LogRow`. Purely presentational.
function LogTableSkeleton({
  rows = 14,
  showService,
}: {
  rows?: number
  showService: boolean
}) {
  return (
    <div aria-busy>
      {Array.from({ length: rows }, (_, i) => (
        <div
          className="border-tertiary grid items-center gap-2.5 border-b px-3 py-2.5 last:border-0"
          key={i}
          style={{ gridTemplateColumns: gridColumns(showService) }}
        >
          <Sk h={12} r={2} w={12} />
          <Sk line w={140} />
          <Sk h={16} r={3} w={64} />
          <Sk h={16} r={3} w={44} />
          {showService && <Sk line w={120} />}
          <Sk line w={`${55 + ((i * 17) % 40)}%`} />
        </div>
      ))}
    </div>
  )
}

// The custom range of a link, when both dates are valid and the start
// is before the end.
function parseCustomRange(
  start: null | string,
  end: null | string,
): undefined | { end: Date; start: Date } {
  if (!start || !end) return undefined
  const s = new Date(start)
  const e = new Date(end)
  return s.getTime() < e.getTime() ? { end: e, start: s } : undefined
}

function rangeToDatetimes(
  rangeKey: RelativeRange,
  customStart?: Date,
  customEnd?: Date,
) {
  if (customStart && customEnd) {
    return {
      end: customEnd.toISOString(),
      start: customStart.toISOString(),
    }
  }
  const range = RANGES.find((r) => r.key === rangeKey)!
  const end = new Date()
  const start = new Date(end.getTime() - range.ms)
  return { end: end.toISOString(), start: start.toISOString() }
}

/** An error message with a Try again button. */
function RetryNotice({
  className,
  message,
  onRetry,
}: {
  className?: string
  message: ReactNode
  onRetry: () => void
}) {
  return (
    <div
      className={`flex items-center justify-center gap-3 text-xs ${className ?? ''}`}
    >
      <div className="text-danger">{message}</div>
      <Button onClick={onRetry} size="sm" variant="outline">
        Try again
      </Button>
    </div>
  )
}

function SevBadge({ level }: { level: null | string }) {
  const lv = (level ?? 'INFO').toUpperCase()
  const cls =
    lv === 'ERROR' || lv === 'FATAL'
      ? 'bg-danger text-danger'
      : lv === 'WARN' || lv === 'WARNING'
        ? 'bg-warning text-warning'
        : lv === 'DEBUG'
          ? 'bg-secondary text-tertiary'
          : 'bg-info text-info'
  return (
    <span
      className={`inline-flex h-5 max-w-full items-center overflow-hidden rounded px-1.5 font-mono text-[10px] font-medium text-ellipsis whitespace-nowrap ${cls}`}
    >
      {lv === 'WARNING' ? 'WARN' : lv === 'FATAL' ? 'ERROR' : lv}
    </span>
  )
}

// The starting environments: the saved or URL environments that exist,
// else the default environments of the source that exist, else the
// fallback.
function startingEnvs(
  wanted: string[],
  available: string[],
  sourceDefaults: string[],
  fallback: string[],
): string[] {
  const exists = new Set(available)
  const saved = wanted.filter((s) => exists.has(s))
  if (saved.length > 0) return saved
  const defaults = sourceDefaults.filter((s) => exists.has(s))
  return defaults.length > 0 ? defaults : fallback
}
