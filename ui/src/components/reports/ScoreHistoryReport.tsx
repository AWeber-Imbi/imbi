import { useEffect, useMemo, useRef, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import {
  LayoutTemplate,
  LucideProps,
  PencilLine,
  RefreshCw,
  Server,
  SlidersHorizontal,
} from 'lucide-react'

import {
  getScoreHistoryByTeam,
  getScoreHistoryFeed,
  GlobalScoreEvent,
  listTeams,
  ScoreChangeReason,
  TeamScoreSeries,
} from '@/api/endpoints'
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
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { parseServerTs, toDateOnlyIso } from '@/lib/formatDate'
import { Team } from '@/types'

import { ScorePill } from './ScorePill'

const scoreDelta = (e: GlobalScoreEvent) =>
  e.previous_score != null ? e.score - e.previous_score : null

/** The reason kind of an event: a known reason, or a user's edit. */
const reasonKey = (e: GlobalScoreEvent) => {
  const reason = e.change_reason ?? ''
  if (reason in REASON_META) return reason
  return reason.includes('@') ? 'attribute_change' : reason
}

const reasonLabel = (key: string) =>
  REASON_META[key as ScoreChangeReason]?.label ??
  (key ? key.charAt(0).toUpperCase() + key.slice(1) : 'None')

const EVENT_ACCESSORS = {
  delta: scoreDelta,
  project: (e: GlobalScoreEvent) => e.project_name,
  reason: (e: GlobalScoreEvent) => reasonLabel(reasonKey(e)),
  score: (e: GlobalScoreEvent) => e.score,
  team: (e: GlobalScoreEvent) => e.team_key,
  when: (e: GlobalScoreEvent) => parseServerTs(e.timestamp),
}

const RANGES: { label: string; value: Range }[] = [
  { label: '30d', value: '30d' },
  { label: '90d', value: '90d' },
  { label: '1y', value: '1y' },
  { label: 'All', value: 'all' },
]

interface ChartSeries {
  color: string
  key: string
  name: string
  points: { score: number; timestamp: string }[]
}

type LucideIcon = React.FC<LucideProps>

type Range = '1y' | '30d' | '90d' | 'all'

export function ScoreHistoryReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''

  const [range, setRange] = useState<Range>('1y')

  const rangeParams = useMemo(() => getRangeParams(range), [range])

  const { data: historyData, isLoading: historyLoading } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) =>
      getScoreHistoryByTeam(
        { granularity: 'day', org: orgSlug, ...rangeParams },
        signal,
      ),
    queryKey: ['scoreHistoryByTeam', orgSlug, range],
    staleTime: 120_000,
  })

  const { data: feedData, isLoading: feedLoading } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) =>
      getScoreHistoryFeed({ ...rangeParams, limit: 200, org: orgSlug }, signal),
    queryKey: ['scoreHistoryFeed', orgSlug, range],
    staleTime: 120_000,
  })

  const { data: teams, isLoading: teamsLoading } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listTeams(orgSlug, signal),
    queryKey: ['teams', orgSlug],
    staleTime: 120_000,
  })

  const isLoading = historyLoading || teamsLoading

  const teamBySlug = useMemo(
    () => new Map<string, Team>((teams ?? []).map((t) => [t.slug, t])),
    [teams],
  )

  const series: (TeamScoreSeries & { color: string; name: string })[] =
    useMemo(() => {
      const raw = historyData?.teams ?? []
      return raw.map((s, i) => ({
        ...s,
        color: TEAM_COLORS[i % TEAM_COLORS.length],
        name: teamBySlug.get(s.key)?.name ?? s.key,
      }))
    }, [historyData, teamBySlug])

  return (
    <div className="flex flex-col gap-5">
      <div className="flex items-center gap-3">
        <SegmentedControl
          ariaLabel="Time range"
          onValueChange={(v) => setRange(v as Range)}
          value={range}
        >
          {RANGES.map((r) => (
            <SegmentedControlItem key={r.value} value={r.value}>
              {r.label}
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
      </div>

      {/* Chart card */}
      <div className="border-tertiary bg-primary overflow-hidden rounded-lg border p-[18px]">
        <div className="text-overline text-tertiary mb-3.5 tracking-wide uppercase">
          Avg score by team
        </div>

        {isLoading ? (
          <ChartSkeleton />
        ) : series.length === 0 ? (
          <div className="text-tertiary flex h-56 items-center justify-center text-sm">
            No score data for this period.
          </div>
        ) : (
          <MultiLineChart series={series} />
        )}
      </div>

      {/* Feed card */}
      <div className="border-tertiary bg-primary overflow-hidden rounded-lg border">
        <div className="border-tertiary border-b px-[18px] py-3.5">
          <div className="text-overline text-tertiary tracking-wide uppercase">
            Change events
          </div>
          <div className="text-tertiary mt-0.5 text-xs">
            Recent score recomputations across all projects. Newest first by
            default.
          </div>
        </div>
        <GlobalEventFeed
          events={feedData ?? []}
          loading={feedLoading}
          teamBySlug={teamBySlug}
        />
      </div>
    </div>
  )
}

function ChangeEventsSkeleton() {
  return Array.from({ length: 6 }, (_, i) => (
    <TableRow aria-busy className="hover:bg-transparent" key={i}>
      <TableCell className="px-[18px]">
        <Sk h={20} r={4} w={48} />
        <Sk className="mt-0.5" h={16.5} r={4} w={64} />
      </TableCell>
      <TableCell>
        <Sk h={20} r={4} w={72} />
      </TableCell>
      <TableCell>
        <Sk line w={120} />
      </TableCell>
      <TableCell>
        <Sk line w={80} />
      </TableCell>
      <TableCell>
        <Sk className="ml-auto" line w={56} />
      </TableCell>
      <TableCell className="px-[18px]">
        <Sk className="ml-auto" h={22} r={6} w={36} />
      </TableCell>
    </TableRow>
  ))
}

/** The chart at its loaded height: the plot, then the legend row. */
function ChartSkeleton() {
  return (
    <div aria-busy>
      <Sk h={260} r={6} w="100%" />
      <div className="border-tertiary mt-3 flex gap-5 border-t pt-3">
        {[72, 96, 64].map((w) => (
          <Sk h={16} key={w} r={4} w={w} />
        ))}
      </div>
    </div>
  )
}

function fmtDate(iso: string): string {
  const d = parseServerTs(iso)
  return d.toLocaleString(undefined, {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  })
}

function fmtRel(iso: string): string {
  const ms = Date.now() - parseServerTs(iso).getTime()
  const min = Math.round(ms / 60000)
  if (min < 60) return `${min}m ago`
  const hr = Math.round(min / 60)
  if (hr < 24) return `${hr}h ago`
  const dy = Math.round(hr / 24)
  if (dy < 30) return `${dy}d ago`
  return `${Math.round(dy / 30)}mo ago`
}

function getRangeParams(range: Range): { from?: string; to?: string } {
  if (range === 'all') return {}
  const days = range === '30d' ? 30 : range === '90d' ? 90 : 365
  const from = new Date()
  from.setDate(from.getDate() - days)
  return { from: from.toISOString() }
}

function GlobalEventFeed({
  events,
  loading,
  teamBySlug,
}: {
  events: GlobalScoreEvent[]
  loading: boolean
  teamBySlug: Map<string, Team>
}) {
  const { facet, matches } = useTableFacets(
    ['reason', 'team'] as const,
    (e: GlobalScoreEvent, key) => [
      key === 'reason' ? reasonKey(e) : e.team_key,
    ],
    events,
  )
  const shown = events.filter(matches)
  const { sorted, ...sort } = useSort(shown, EVENT_ACCESSORS)
  const teamName = (slug: string) => teamBySlug.get(slug)?.name ?? slug
  const head = (key: keyof typeof EVENT_ACCESSORS, text: string) => (
    <SortButton column={key} sort={sort}>
      {text}
    </SortButton>
  )
  const message = loading
    ? null
    : events.length === 0
      ? 'No change events for this period.'
      : shown.length === 0
        ? 'No change events match these filters.'
        : null
  return (
    <Table aria-label="Score change events">
      <TableHeader>
        <TableRow className="hover:bg-transparent">
          <TableHead
            aria-sort={sort.ariaSort('when')}
            className="w-28 px-[18px]"
          >
            {head('when', 'When')}
          </TableHead>
          <TableHead aria-sort={sort.ariaSort('reason')} className="w-32">
            {headerWithFilter(
              head('reason', 'Reason'),
              facet('reason', 'reason', reasonLabel),
            )}
          </TableHead>
          <TableHead aria-sort={sort.ariaSort('project')}>
            {head('project', 'Project')}
          </TableHead>
          <TableHead aria-sort={sort.ariaSort('team')}>
            {headerWithFilter(
              head('team', 'Team'),
              facet('team', 'team', teamName),
            )}
          </TableHead>
          <TableHead aria-sort={sort.ariaSort('score')} className="text-right">
            {head('score', 'Score')}
          </TableHead>
          <TableHead
            aria-sort={sort.ariaSort('delta')}
            className="w-24 px-[18px] text-right"
          >
            {head('delta', 'Delta')}
          </TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {loading && <ChangeEventsSkeleton />}
        {message && (
          <TableRow className="hover:bg-transparent">
            <TableCell
              className="text-tertiary py-10 text-center text-sm"
              colSpan={6}
            >
              {message}
            </TableCell>
          </TableRow>
        )}
        {!loading &&
          sorted.map((e, i) => {
            const delta = scoreDelta(e)
            return (
              <TableRow key={i}>
                <TableCell className="px-[18px]">
                  <div className="text-primary text-xs font-medium">
                    {fmtRel(e.timestamp)}
                  </div>
                  <div className="text-tertiary mt-0.5 font-mono text-[11px]">
                    {toDateOnlyIso(parseServerTs(e.timestamp))}
                  </div>
                </TableCell>
                <TableCell>
                  <ReasonChip reason={e.change_reason ?? ''} />
                </TableCell>
                <TableCell className="text-primary max-w-60 truncate text-[12px] font-medium">
                  {e.project_name}
                </TableCell>
                <TableCell className="text-tertiary text-[12px]">
                  {teamName(e.team_key)}
                </TableCell>
                <TableCell className="text-right font-mono tabular-nums">
                  {e.previous_score != null && (
                    <span className="text-tertiary text-xs">
                      {Math.round(e.previous_score)}
                      {' → '}
                    </span>
                  )}
                  <span className="text-primary text-sm font-semibold">
                    {Math.round(e.score)}
                  </span>
                </TableCell>
                <TableCell className="px-[18px] text-right">
                  <ScorePill delta digits={0} value={delta} />
                </TableCell>
              </TableRow>
            )
          })}
      </TableBody>
    </Table>
  )
}

function MultiLineChart({ series }: { series: ChartSeries[] }) {
  const containerRef = useRef<HTMLDivElement>(null)
  const [W, setW] = useState(720)
  const [hoveredTsIdx, setHoveredTsIdx] = useState<null | number>(null)

  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const obs = new ResizeObserver(([entry]) => {
      const w = entry.contentRect.width
      if (w > 0) setW(Math.round(w))
    })
    obs.observe(el)
    return () => obs.disconnect()
  }, [])

  const H = 260
  const padL = 40
  const padR = 16
  const padT = 14
  const padB = 28
  const innerW = W - padL - padR
  const innerH = H - padT - padB

  const allTimestamps = useMemo(() => {
    const tsSet = new Set<string>()
    for (const s of series) {
      for (const pt of s.points) tsSet.add(pt.timestamp)
    }
    return [...tsSet].sort()
  }, [series])

  const minTsMs = useMemo(
    () =>
      allTimestamps.length > 0 ? parseServerTs(allTimestamps[0]).getTime() : 0,
    [allTimestamps],
  )
  const maxTsMs = useMemo(
    () =>
      allTimestamps.length > 0
        ? parseServerTs(allTimestamps[allTimestamps.length - 1]).getTime()
        : 1,
    [allTimestamps],
  )
  const tsRangeMs = maxTsMs - minTsMs || 1

  const xForTs = (ts: string) => {
    const t = parseServerTs(ts).getTime()
    return padL + ((t - minTsMs) / tsRangeMs) * innerW
  }

  const allScores = series.flatMap((s) => s.points.map((p) => p.score))
  const rawMin = allScores.length > 0 ? Math.min(...allScores) : 0
  const yMin = Math.max(0, Math.floor(rawMin / 10) * 10 - 10)
  const yMax = 100
  const yRange = yMax - yMin || 1

  const yFor = (score: number) => padT + (1 - (score - yMin) / yRange) * innerH

  const yTicks = Array.from(
    { length: Math.floor((yMax - yMin) / 10) + 1 },
    (_, i) => yMin + i * 10,
  )

  const xTickIndices =
    allTimestamps.length <= 6
      ? allTimestamps.map((_, i) => i)
      : [0, 1, 2, 3, 4, 5].map((n) =>
          Math.round((n * (allTimestamps.length - 1)) / 5),
        )

  // Carry-forward: each series line is continuous — gaps use last known score.
  // The pen only lifts before the series has any data at all.
  const seriesPaths = useMemo(
    () =>
      series.map((s) => {
        const ptMap = new Map(s.points.map((p) => [p.timestamp, p.score]))
        let d = ''
        let lastScore: null | number = null
        let pen: 'down' | 'up' = 'up'
        for (const ts of allTimestamps) {
          const score = ptMap.get(ts)
          if (score != null) lastScore = score
          if (lastScore == null) continue
          const x = xForTs(ts).toFixed(1)
          const y = yFor(lastScore).toFixed(1)
          d += pen === 'up' ? `M${x},${y}` : `L${x},${y}`
          pen = 'down'
        }
        return d
      }),
    // xForTs and yFor are derived from the other deps listed here
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      series,
      allTimestamps,
      minTsMs,
      tsRangeMs,
      padL,
      innerW,
      yMin,
      yRange,
      padT,
      innerH,
    ],
  )

  const handleMouseMove = (e: React.MouseEvent<SVGSVGElement>) => {
    const rect = e.currentTarget.getBoundingClientRect()
    const mouseX = e.clientX - rect.left
    if (allTimestamps.length === 0) return
    let bestI = 0
    let bestDist = Infinity
    for (let i = 0; i < allTimestamps.length; i++) {
      const dist = Math.abs(xForTs(allTimestamps[i]) - mouseX)
      if (dist < bestDist) {
        bestDist = dist
        bestI = i
      }
    }
    setHoveredTsIdx(bestI)
  }

  const hoveredTs = hoveredTsIdx != null ? allTimestamps[hoveredTsIdx] : null
  const hoveredX = hoveredTs != null ? xForTs(hoveredTs) : null

  // For hover dots, use carry-forward value so dots appear even in gap buckets
  const hoveredValues = useMemo(() => {
    if (hoveredTs == null) return []
    return series.map((s) => {
      const ptMap = new Map(s.points.map((p) => [p.timestamp, p.score]))
      let lastScore: null | number = null
      for (const ts of allTimestamps) {
        const score = ptMap.get(ts)
        if (score != null) lastScore = score
        if (ts === hoveredTs) break
      }
      return { color: s.color, name: s.name, score: lastScore }
    })
  }, [hoveredTs, series, allTimestamps])

  const hoveredScores = hoveredValues.filter(
    (v): v is { color: string; name: string; score: number } => v.score != null,
  )

  if (allTimestamps.length === 0) {
    return (
      <div className="text-tertiary flex h-56 items-center justify-center text-sm">
        No score data for this period.
      </div>
    )
  }

  const tipLineH = 16
  const tipPad = 12
  const tipW = 180
  const tipH = tipPad * 2 + 18 + hoveredScores.length * tipLineH
  const tipX =
    hoveredX != null && hoveredX + tipW + 16 > W - padR
      ? (hoveredX ?? 0) - tipW - 8
      : (hoveredX ?? 0) + 12
  const tipY = padT + 4

  return (
    <div ref={containerRef} style={{ width: '100%' }}>
      <svg
        height={H}
        onMouseLeave={() => setHoveredTsIdx(null)}
        onMouseMove={handleMouseMove}
        style={{ cursor: 'crosshair', display: 'block', overflow: 'visible' }}
        width={W}
      >
        {/* y-axis grid */}
        {yTicks.map((t) => (
          <g key={t}>
            <line
              stroke="var(--border-color-tertiary)"
              strokeWidth="1"
              x1={padL}
              x2={W - padR}
              y1={yFor(t)}
              y2={yFor(t)}
            />
            <text
              fill="var(--text-color-tertiary)"
              fontFamily="var(--font-sans)"
              fontSize="11"
              textAnchor="end"
              x={padL - 4}
              y={yFor(t) + 4}
            >
              {t}
            </text>
          </g>
        ))}

        {/* x-axis labels */}
        {xTickIndices.map((i) => (
          <text
            fill="var(--text-color-tertiary)"
            fontFamily="var(--font-sans)"
            fontSize="11"
            key={i}
            textAnchor="middle"
            x={xForTs(allTimestamps[i])}
            y={H - 6}
          >
            {fmtDate(allTimestamps[i])}
          </text>
        ))}

        {/* Series lines */}
        {seriesPaths.map((d, i) => (
          <path
            d={d}
            fill="none"
            key={series[i].key}
            stroke={series[i].color}
            strokeWidth="1.5"
          />
        ))}

        {/* Hover crosshair */}
        {hoveredX != null && (
          <line
            pointerEvents="none"
            stroke="var(--border-color-secondary)"
            strokeWidth="1"
            x1={hoveredX}
            x2={hoveredX}
            y1={padT}
            y2={padT + innerH}
          />
        )}

        {/* Hover dots */}
        {hoveredTs != null &&
          hoveredValues.map((v) => {
            if (v.score == null) return null
            return (
              <circle
                cx={hoveredX!}
                cy={yFor(v.score)}
                fill="var(--background-color-primary)"
                key={v.name}
                pointerEvents="none"
                r={4}
                stroke={v.color}
                strokeWidth="1.5"
              />
            )
          })}

        {/* Hover tooltip */}
        {hoveredTs != null && hoveredScores.length > 0 && (
          <g pointerEvents="none">
            <rect
              fill="var(--background-color-primary)"
              filter="drop-shadow(0 4px 10px rgba(26,26,24,0.10))"
              height={tipH}
              rx="6"
              stroke="var(--border-color-secondary)"
              width={tipW}
              x={tipX}
              y={tipY}
            />
            <text
              fill="var(--text-color-tertiary)"
              fontFamily="var(--font-sans)"
              fontSize="10"
              fontWeight="500"
              letterSpacing="0.06em"
              x={tipX + tipPad}
              y={tipY + tipPad + 6}
            >
              {fmtDate(hoveredTs).toUpperCase()}
            </text>
            {hoveredScores.map((hs, i) => (
              <g key={hs.name}>
                <circle
                  cx={tipX + tipPad + 4}
                  cy={tipY + tipPad + 20 + i * tipLineH + 3}
                  fill={hs.color}
                  r={3.5}
                />
                <text
                  fill="var(--text-color-secondary)"
                  fontFamily="var(--font-sans)"
                  fontSize="11"
                  x={tipX + tipPad + 14}
                  y={tipY + tipPad + 20 + i * tipLineH + 7}
                >
                  {hs.name.length > 16 ? hs.name.slice(0, 15) + '…' : hs.name}
                </text>
                <text
                  fill="var(--text-color-primary)"
                  fontFamily="var(--font-mono)"
                  fontSize="11"
                  fontWeight="600"
                  textAnchor="end"
                  x={tipX + tipW - tipPad}
                  y={tipY + tipPad + 20 + i * tipLineH + 7}
                >
                  {hs.score.toFixed(1)}
                </text>
              </g>
            ))}
          </g>
        )}
      </svg>

      {/* Legend */}
      <div className="border-tertiary mt-3 flex flex-wrap items-center gap-x-5 gap-y-2 border-t pt-3">
        {series.map((s) => (
          <span
            className="inline-flex items-center gap-1.5 text-xs"
            key={s.key}
          >
            <span
              className="inline-block h-0.75 w-5 rounded-full"
              style={{ background: s.color }}
            />
            <span className="text-secondary">{s.name}</span>
          </span>
        ))}
      </div>
    </div>
  )
}

function ReasonChip({ reason }: { reason: string }) {
  const meta = REASON_META[reason as ScoreChangeReason]
  if (meta) {
    const { Icon } = meta
    return (
      <span
        className={`inline-flex h-5 items-center gap-1 rounded px-1.5 text-[11px] font-medium ${meta.bgClass} ${meta.textClass}`}
      >
        <Icon size={10} />
        {meta.label}
      </span>
    )
  }
  if (reason.includes('@')) {
    const { Icon } = REASON_META.attribute_change
    const username = reason.split('@')[0]
    return (
      <IconTooltip label={reason}>
        <span
          className={`inline-flex h-5 items-center gap-1 rounded px-1.5 text-[11px] font-medium ${REASON_META.attribute_change.bgClass} ${REASON_META.attribute_change.textClass}`}
          tabIndex={0}
        >
          <Icon size={10} />
          {username}
        </span>
      </IconTooltip>
    )
  }
  return (
    <span className="bg-secondary text-secondary inline-flex h-5 items-center rounded px-1.5 text-[11px] font-medium">
      {reason.charAt(0).toUpperCase() + reason.slice(1)}
    </span>
  )
}

const REASON_META: Record<
  ScoreChangeReason,
  {
    bgClass: string
    dot: string
    Icon: LucideIcon
    label: string
    textClass: string
  }
> = {
  attribute_change: {
    bgClass: 'bg-info',
    dot: '#3d86d1',
    Icon: PencilLine,
    label: 'Attribute',
    textClass: 'text-info',
  },
  blueprint_change: {
    bgClass: 'bg-accent',
    dot: '#7f77dd',
    Icon: LayoutTemplate,
    label: 'Blueprint',
    textClass: 'text-accent',
  },
  bulk_rescore: {
    bgClass: 'bg-secondary',
    dot: '#888780',
    Icon: RefreshCw,
    label: 'Rescore',
    textClass: 'text-secondary',
  },
  policy_change: {
    bgClass: 'bg-warning',
    dot: '#ef9f27',
    Icon: SlidersHorizontal,
    label: 'Policy',
    textClass: 'text-warning',
  },
  system: {
    bgClass: 'bg-secondary',
    dot: '#aaa9a5',
    Icon: Server,
    label: 'System',
    textClass: 'text-secondary',
  },
}

const TEAM_COLORS = [
  '#4e79a7',
  '#e15759',
  '#76b7b2',
  '#59a14f',
  '#b07aa1',
  '#f28e2b',
  '#ff9da7',
  '#9c755f',
  '#4bc6d8',
  '#a0b37e',
]
