import { useEffect, useMemo, useRef, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'

import { listTeams, ScoreRollupRow } from '@/api/endpoints'
import { useTeamScoreRollup } from '@/components/teams/teamData'
import { Button } from '@/components/ui/button'
import { Sk } from '@/components/ui/skeleton'
import { SortButton, useSort } from '@/components/ui/sortable'
import { StatCard } from '@/components/ui/stat-card'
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
import { useOrganization } from '@/contexts/OrganizationContext'
import { parseServerTs } from '@/lib/formatDate'
import { Team } from '@/types'

import { ScorePill, scoreVariant } from './ScorePill'

interface BarChartProps {
  rows: TeamRow[]
}

interface TeamRow extends ScoreRollupRow {
  name: string
  project_count?: number
}

const TEAM_SORT = {
  avg: (r: TeamRow) => r.avg_score,
  best: (r: TeamRow) => r.latest_score,
  last: (r: TeamRow) =>
    r.last_updated ? parseServerTs(r.last_updated).getTime() : null,
  team: (r: TeamRow) => r.name,
}

export function TeamKPIReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''

  const {
    data: rollup,
    error: rollupError,
    isLoading: rollupLoading,
    refetch: refetchRollup,
  } = useTeamScoreRollup(orgSlug)

  const {
    data: teams,
    error: teamsError,
    isLoading: teamsLoading,
    refetch: refetchTeams,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listTeams(orgSlug, signal),
    queryKey: ['teams', orgSlug],
    staleTime: 120_000,
  })

  const isLoading = rollupLoading || teamsLoading
  const hasError = !!(rollupError || teamsError)

  function refetchAll() {
    void refetchRollup()
    void refetchTeams()
  }

  const rows: TeamRow[] = useMemo(() => {
    if (!rollup) return []
    const teamBySlug = new Map<string, Team>(
      (teams ?? []).map((t) => [t.slug, t]),
    )
    return rollup.map((r) => ({
      ...r,
      name: teamBySlug.get(r.key)?.name ?? r.key,
    }))
  }, [rollup, teams])

  const { sorted, ...sort } = useSort(rows, TEAM_SORT, {
    dir: 'desc',
    key: 'avg',
  })
  const { facet, matches } = useTableFacets(
    ['team'] as const,
    (r: TeamRow) => [r.key],
    rows,
  )
  const teamName = (slug: string) =>
    rows.find((r) => r.key === slug)?.name ?? slug
  const shown = sorted.filter(matches)
  const top = rows.length > 0 ? Math.max(...rows.map((r) => r.avg_score)) : null

  const avgOfAvgs =
    rows.length > 0
      ? rows.reduce((s, r) => s + r.avg_score, 0) / rows.length
      : null

  return (
    <div className="flex flex-col gap-5">
      {/* Summary stat row */}
      <div className="grid grid-cols-3 gap-4">
        <StatCard
          label="Teams tracked"
          loading={isLoading}
          value={isLoading || hasError ? '—' : String(rows.length)}
        />
        <StatCard
          label="Org avg score"
          loading={isLoading}
          value={
            isLoading || hasError || avgOfAvgs == null
              ? '—'
              : fmtScore(avgOfAvgs)
          }
          valueColor={avgOfAvgs != null ? scoreColor(avgOfAvgs) : undefined}
        />
        <StatCard
          label="Top team score"
          loading={isLoading}
          value={isLoading || hasError || top == null ? '—' : fmtScore(top)}
          valueColor={top != null ? scoreColor(top) : undefined}
        />
      </div>

      {/* Bar chart card */}
      <div className="border-tertiary bg-primary overflow-hidden rounded-lg border p-[18px]">
        <div className="mb-4 flex items-center justify-between">
          <div>
            <div className="text-overline text-tertiary tracking-wide uppercase">
              Avg score by team
            </div>
            <div className="text-tertiary mt-0.5 text-xs">
              Bar = avg across all projects · tick = best project score
            </div>
          </div>
          <Button onClick={refetchAll} size="sm" variant="outline">
            <RefreshCw />
            Refresh
          </Button>
        </div>

        {isLoading ? (
          <Sk h={160} r={6} w="100%" />
        ) : hasError ? (
          <div className="text-danger flex h-40 items-center justify-center text-sm">
            Failed to load report data. Please try again.
          </div>
        ) : rows.length === 0 ? (
          <div className="text-tertiary flex h-40 items-center justify-center text-sm">
            No score data yet. Projects need to be scored first.
          </div>
        ) : (
          <TeamBarChart rows={rows} />
        )}
      </div>

      {/* Table card */}
      <div className="border-tertiary bg-primary overflow-hidden rounded-lg border">
        <div className="border-tertiary border-b px-[18px] py-3.5">
          <div className="text-overline text-tertiary tracking-wide uppercase">
            Team details
          </div>
        </div>
        <Table aria-label="Team details">
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <TableHead
                aria-sort={sort.ariaSort('team')}
                className="px-[18px]"
              >
                {headerWithFilter(
                  <SortButton column="team" sort={sort}>
                    Team
                  </SortButton>,
                  facet('team', 'team', teamName),
                )}
              </TableHead>
              <TableHead
                aria-sort={sort.ariaSort('avg')}
                className="text-right"
              >
                <SortButton column="avg" sort={sort}>
                  Avg score
                </SortButton>
              </TableHead>
              <TableHead
                aria-sort={sort.ariaSort('best')}
                className="text-right"
              >
                <SortButton column="best" sort={sort}>
                  Best project
                </SortButton>
              </TableHead>
              <TableHead
                aria-sort={sort.ariaSort('last')}
                className="px-[18px] text-right"
              >
                <SortButton column="last" sort={sort}>
                  Last scored
                </SortButton>
              </TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading ? (
              <TeamRowsSkeleton />
            ) : hasError ? (
              <Message className="text-danger">
                Failed to load report data.{' '}
                <Button
                  className="h-auto p-0 text-sm"
                  onClick={refetchAll}
                  variant="link"
                >
                  Retry
                </Button>
              </Message>
            ) : shown.length === 0 ? (
              <Message>
                {rows.length === 0
                  ? 'No data available.'
                  : 'No teams match these filters.'}
              </Message>
            ) : (
              shown.map((row) => (
                <TableRow key={row.key}>
                  <TableCell className="text-primary px-[18px] font-medium">
                    {row.name}
                    <span className="text-tertiary ml-2 font-mono text-[11px]">
                      {row.key}
                    </span>
                  </TableCell>
                  <TableCell className="text-right">
                    <ScorePill value={row.avg_score} />
                  </TableCell>
                  <TableCell className="text-right">
                    <ScorePill value={row.latest_score} />
                  </TableCell>
                  <TableCell className="text-tertiary px-[18px] text-right font-mono text-xs">
                    {fmtRelative(row.last_updated)}
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </div>
    </div>
  )
}

function fmtRelative(iso: null | string): string {
  if (!iso) return '—'
  const ms = Date.now() - parseServerTs(iso).getTime()
  const min = Math.round(ms / 60000)
  if (min < 60) return `${min}m ago`
  const hr = Math.round(min / 60)
  if (hr < 24) return `${hr}h ago`
  return `${Math.round(hr / 24)}d ago`
}

function fmtScore(n: number): string {
  return n.toFixed(1)
}

/** One line of text across the table: an error or the empty state. */
function Message({
  children,
  className = 'text-tertiary',
}: {
  children: React.ReactNode
  className?: string
}) {
  return (
    <TableRow className="hover:bg-transparent">
      <TableCell
        className={`py-10 text-center text-sm ${className}`}
        colSpan={4}
      >
        {children}
      </TableCell>
    </TableRow>
  )
}

// The thresholds come from scoreVariant, so bars match the badges.
const SCORE_BG = {
  danger: 'var(--background-color-danger)',
  success: 'var(--background-color-success)',
  warning: 'var(--background-color-warning)',
}
const SCORE_TEXT = {
  danger: 'var(--text-color-danger)',
  success: 'var(--text-color-success)',
  warning: 'var(--text-color-warning)',
}
const scoreBgColor = (score: number) => SCORE_BG[scoreVariant(score)]
const scoreColor = (score: number) => SCORE_TEXT[scoreVariant(score)]
function TeamBarChart({ rows }: BarChartProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const [W, setW] = useState(640)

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

  if (rows.length === 0) return null

  const BAR_H = 22
  const GAP = 10
  const PAD_TOP = 20
  const PAD_LEFT = 140
  const PAD_RIGHT = 60
  const PAD_BOTTOM = 32
  const innerW = W - PAD_LEFT - PAD_RIGHT

  const sorted = [...rows].sort((a, b) => b.avg_score - a.avg_score)
  const H = PAD_TOP + sorted.length * (BAR_H + GAP) - GAP + PAD_BOTTOM

  const xFor = (score: number) => (score / 100) * innerW

  const xTicks = [0, 25, 50, 75, 100]

  return (
    <div ref={containerRef} style={{ width: '100%' }}>
      <svg
        height={H}
        style={{ display: 'block', overflow: 'visible' }}
        width={W}
      >
        {/* x-axis grid lines */}
        {xTicks.map((t) => (
          <g key={t}>
            <line
              stroke="var(--border-color-tertiary)"
              strokeWidth="1"
              x1={PAD_LEFT + xFor(t)}
              x2={PAD_LEFT + xFor(t)}
              y1={PAD_TOP}
              y2={H - PAD_BOTTOM}
            />
            <text
              fill="var(--text-color-tertiary)"
              fontFamily="var(--font-sans)"
              fontSize="10"
              textAnchor="middle"
              x={PAD_LEFT + xFor(t)}
              y={H - PAD_BOTTOM + 14}
            >
              {t}
            </text>
          </g>
        ))}

        {sorted.map((row, i) => {
          const y = PAD_TOP + i * (BAR_H + GAP)
          const barW = Math.max(2, xFor(row.avg_score))
          const latestX = PAD_LEFT + xFor(row.latest_score)

          return (
            <g key={row.key}>
              {/* Team label */}
              <text
                fill="var(--text-color-primary)"
                fontFamily="var(--font-sans)"
                fontSize="12"
                textAnchor="end"
                x={PAD_LEFT - 8}
                y={y + BAR_H / 2 + 4}
              >
                {row.name.length > 18 ? row.name.slice(0, 17) + '…' : row.name}
              </text>

              {/* Avg score bar background */}
              <rect
                fill="var(--background-color-secondary)"
                height={BAR_H}
                rx="3"
                width={innerW}
                x={PAD_LEFT}
                y={y}
              />

              {/* Avg score bar fill */}
              <rect
                fill={scoreBgColor(row.avg_score)}
                height={BAR_H}
                rx="3"
                width={barW}
                x={PAD_LEFT}
                y={y}
              />

              {/* Latest score tick (max) */}
              <line
                stroke={scoreColor(row.latest_score)}
                strokeWidth="2"
                x1={latestX}
                x2={latestX}
                y1={y + 3}
                y2={y + BAR_H - 3}
              />

              {/* Score label */}
              <text
                fill={scoreColor(row.avg_score)}
                fontFamily="var(--font-mono)"
                fontSize="11"
                fontWeight="500"
                textAnchor="start"
                x={PAD_LEFT + barW + 6}
                y={y + BAR_H / 2 + 4}
              >
                {fmtScore(row.avg_score)}
              </text>
            </g>
          )
        })}
      </svg>
    </div>
  )
}

function TeamRowsSkeleton() {
  return Array.from({ length: 6 }, (_, i) => (
    <TableRow aria-busy className="hover:bg-transparent" key={i}>
      <TableCell className="px-[18px]">
        <Sk line w={140} />
      </TableCell>
      <TableCell>
        <Sk className="ml-auto" h={26} r={6} w={48} />
      </TableCell>
      <TableCell>
        <Sk className="ml-auto" h={26} r={6} w={48} />
      </TableCell>
      <TableCell className="px-[18px]">
        <Sk className="ml-auto" line w={56} />
      </TableCell>
    </TableRow>
  ))
}
