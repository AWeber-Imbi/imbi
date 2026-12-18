import { useMemo } from 'react'

import { useQuery } from '@tanstack/react-query'

import {
  getMonthlyImprovement,
  listTeams,
  MonthlyImprovementRow,
} from '@/api/endpoints'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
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
import { useOrganization } from '@/contexts/OrganizationContext'
import { useUrlParam } from '@/hooks/useUrlParam'
import { Team } from '@/types'

import { ScorePill } from './ScorePill'

const MONTH_NAMES = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
]

interface MonthOption {
  label: string
  month: number
  year: number
}

interface TeamRow extends MonthlyImprovementRow {
  name: string
}

const ACCESSORS = {
  improvement: (r: TeamRow) => r.improvement,
  name: (r: TeamRow) => r.name,
  score: (r: TeamRow) => r.current_avg_score,
}

/** The `month` search param of a month: `2026-12`. */
const monthKey = (m: MonthOption) =>
  `${m.year}-${String(m.month).padStart(2, '0')}`

export function MonthlyImprovementReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const orgName = selectedOrganization?.name ?? 'Org'

  const monthOptions = useMemo<MonthOption[]>(() => {
    const opts: MonthOption[] = []
    const now = new Date()
    for (let i = 0; i < 12; i++) {
      const d = new Date(now.getFullYear(), now.getMonth() - i, 1)
      opts.push({
        label: `${MONTH_NAMES[d.getMonth()]} ${d.getFullYear()}`,
        month: d.getMonth() + 1,
        year: d.getFullYear(),
      })
    }
    return opts
  }, [])

  const [month, setMonth] = useUrlParam('month', monthKey(monthOptions[0]))
  const selected =
    monthOptions.find((m) => monthKey(m) === month) ?? monthOptions[0]

  const {
    data: rawRows,
    error: rowsError,
    isLoading: rowsLoading,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) =>
      getMonthlyImprovement(
        { month: selected.month, org: orgSlug, year: selected.year },
        signal,
      ),
    queryKey: ['monthlyImprovement', orgSlug, selected.year, selected.month],
    staleTime: 120_000,
  })

  const {
    data: teams,
    error: teamsError,
    isLoading: teamsLoading,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listTeams(orgSlug, signal),
    queryKey: ['teams', orgSlug],
    staleTime: 120_000,
  })

  const isLoading = rowsLoading || teamsLoading
  const hasError = !!(rowsError || teamsError)

  const rows: TeamRow[] = useMemo(() => {
    if (!rawRows) return []
    const teamBySlug = new Map<string, Team>(
      (teams ?? []).map((t) => [t.slug, t]),
    )
    return rawRows.map((r) => ({
      ...r,
      name: teamBySlug.get(r.key)?.name ?? r.key,
    }))
  }, [rawRows, teams])

  const { sorted, ...sort } = useSort(rows, ACCESSORS, {
    dir: 'desc',
    key: 'improvement',
  })

  // Org-wide aggregates (project_count-weighted)
  const orgWide = useMemo(() => {
    const withCur = rows.filter(
      (r) => r.current_avg_score != null && r.project_count > 0,
    )
    const withImp = rows.filter(
      (r) => r.improvement != null && r.project_count > 0,
    )
    const totalCurWeight = withCur.reduce((s, r) => s + r.project_count, 0)
    const totalImpWeight = withImp.reduce((s, r) => s + r.project_count, 0)
    return {
      avg_score:
        totalCurWeight > 0
          ? withCur.reduce(
              (s, r) => s + r.current_avg_score! * r.project_count,
              0,
            ) / totalCurWeight
          : null,
      improvement:
        totalImpWeight > 0
          ? withImp.reduce((s, r) => s + r.improvement! * r.project_count, 0) /
            totalImpWeight
          : null,
    }
  }, [rows])

  const { facet, matches } = useTableFacets(
    ['team'] as const,
    (r: TeamRow) => [r.key],
    rows,
  )
  const teamName = (slug: string) =>
    rows.find((r) => r.key === slug)?.name ?? slug
  const shown = sorted.filter(matches)

  return (
    <div className="flex flex-col gap-5">
      <div className="flex items-center gap-3">
        <Select onValueChange={setMonth} value={monthKey(selected)}>
          <SelectTrigger aria-label="Month" className="h-8 w-44">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {monthOptions.map((opt) => (
              <SelectItem key={monthKey(opt)} value={monthKey(opt)}>
                {opt.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      <div className="border-tertiary bg-primary overflow-hidden rounded-lg border">
        <Table aria-label="Monthly improvement by team">
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <TableHead aria-sort={sort.ariaSort('name')} className="px-5">
                {headerWithFilter(
                  <SortButton column="name" sort={sort}>
                    Team
                  </SortButton>,
                  facet('team', 'team', teamName),
                )}
              </TableHead>
              <TableHead
                aria-sort={sort.ariaSort('improvement')}
                className="w-56 px-5 text-right"
              >
                <SortButton column="improvement" sort={sort}>
                  Monthly improvement
                </SortButton>
              </TableHead>
              <TableHead
                aria-sort={sort.ariaSort('score')}
                className="w-56 px-5 text-right"
              >
                <SortButton column="score" sort={sort}>
                  Stack health score
                </SortButton>
              </TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading ? (
              <ImprovementRowsSkeleton />
            ) : hasError ? (
              <Message className="text-danger">
                Failed to load report data. Please try again.
              </Message>
            ) : shown.length === 0 ? (
              <Message>
                {rows.length === 0
                  ? `No score data for ${selected.label}.`
                  : 'No teams match these filters.'}
              </Message>
            ) : (
              <>
                {shown.map((row, i) => (
                  <TableRow key={row.key}>
                    <TableCell className="text-primary px-5 text-[13px]">
                      <span className="text-tertiary mr-2 tabular-nums">
                        {i + 1}.
                      </span>
                      {row.name}
                    </TableCell>
                    <TableCell className="px-5 text-right">
                      <ScorePill delta digits={2} value={row.improvement} />
                    </TableCell>
                    <TableCell className="px-5 text-right">
                      <ScorePill value={row.current_avg_score} />
                    </TableCell>
                  </TableRow>
                ))}
                <TableRow className="bg-secondary hover:bg-secondary">
                  <TableCell className="text-primary px-5 text-[13px] font-medium tracking-wide uppercase">
                    {orgName} wide
                  </TableCell>
                  <TableCell className="px-5 text-right">
                    <ScorePill delta digits={2} value={orgWide.improvement} />
                  </TableCell>
                  <TableCell className="px-5 text-right">
                    <ScorePill value={orgWide.avg_score} />
                  </TableCell>
                </TableRow>
              </>
            )}
          </TableBody>
        </Table>
      </div>
    </div>
  )
}

function ImprovementRowsSkeleton() {
  return Array.from({ length: 6 }, (_, i) => (
    <TableRow aria-busy className="hover:bg-transparent" key={i}>
      <TableCell className="px-5">
        <Sk line w="55%" />
      </TableCell>
      <TableCell className="px-5">
        <Sk className="ml-auto" h={26} r={6} w={58} />
      </TableCell>
      <TableCell className="px-5">
        <Sk className="ml-auto" h={26} r={6} w={48} />
      </TableCell>
    </TableRow>
  ))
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
        colSpan={3}
      >
        {children}
      </TableCell>
    </TableRow>
  )
}
