import { useEffect, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { Download, RefreshCw } from 'lucide-react'

import { getPRActivity } from '@/api/endpoints'
import type { PRActivityResponse, PRActivityRow } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { DatePicker } from '@/components/ui/date-picker'
import { Label } from '@/components/ui/label'
import { Sk } from '@/components/ui/skeleton'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  Table,
  TableBody,
  TableCell,
  TableFooter,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { UserIdentity } from '@/components/ui/user-identity'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useUrlParam } from '@/hooks/useUrlParam'
import { downloadCsv } from '@/lib/csv'
import { formatCount } from '@/lib/formatCount'
import { plural } from '@/lib/plural'

interface CountColumn {
  key: string
  label: string
  pick: (row: PRActivityRow) => number
  tone: CountTone
}

type CountTone = 'danger' | 'info' | 'warning'

/**
 * The numeric columns, in PR lifecycle order. `open` and `closed` are
 * current-state breakdowns of the PRs created in-window; `closed` counts
 * only PRs closed without merging.
 */
const COUNT_COLUMNS: CountColumn[] = [
  { key: 'created', label: 'Created', pick: (r) => r.created, tone: 'warning' },
  { key: 'open', label: 'Open', pick: (r) => r.open, tone: 'info' },
  { key: 'closed', label: 'Closed', pick: (r) => r.closed, tone: 'danger' },
  { key: 'merged', label: 'Merged', pick: (r) => r.merged, tone: 'warning' },
]

const ACTIVITY_SORT: Record<string, (row: PRActivityRow) => number | string> = {
  member: (r) => r.display_name ?? r.login,
  ...Object.fromEntries(COUNT_COLUMNS.map((c) => [c.key, c.pick])),
}

const TONE_BACKGROUNDS: Record<CountTone, string> = {
  danger: 'bg-danger',
  info: 'bg-info',
  warning: 'bg-warning',
}

export function PRActivityReport() {
  const orgSlug = useOrgSlug()
  const [appliedSince, setAppliedSince] = useUrlParam('since', defaultSince())
  const [since, setSince] = useState(appliedSince)
  // Back or a link that changes the date changes the date in the picker.
  useEffect(() => setSince(appliedSince), [appliedSince])
  const { data, error, isFetching, loading, refetch, rows } = usePRActivity(
    orgSlug,
    appliedSince,
  )

  return (
    <div className="flex flex-col gap-5">
      <Toolbar
        appliedSince={appliedSince}
        data={data}
        error={error}
        isFetching={isFetching}
        onSinceChange={setSince}
        orgSlug={orgSlug}
        refetch={refetch}
        rows={rows}
        setAppliedSince={setAppliedSince}
        since={since}
      />

      <div className="border-tertiary bg-primary overflow-hidden rounded-lg border">
        <ActivityTable
          appliedSince={appliedSince}
          error={error}
          loading={loading}
          refetch={refetch}
          rows={rows}
        />
      </div>
    </div>
  )
}

function ActivityRowsSkeleton() {
  return Array.from({ length: 8 }, (_, i) => (
    <TableRow aria-busy className="hover:bg-transparent" key={i}>
      <TableCell className="px-[18px] py-2.5">
        <div className="flex items-center gap-2">
          <Sk circle h={20} w={20} />
          <Sk line w={120} />
        </div>
      </TableCell>
      {COUNT_COLUMNS.map((col, c) => (
        <TableCell className={`${countCellX(c)} py-2.5`} key={col.key}>
          <Sk className="ml-auto" h={24} r={3} w="70%" />
        </TableCell>
      ))}
    </TableRow>
  ))
}

function ActivityTable({
  appliedSince,
  error,
  loading,
  refetch,
  rows,
}: {
  appliedSince: string
  error: unknown
  loading: boolean
  refetch: () => Promise<unknown>
  rows: PRActivityRow[]
}) {
  const { facet, matches } = useTableFacets(
    ['member'] as const,
    (r: PRActivityRow) => [r.login],
    rows,
  )
  const shown = rows.filter(matches)
  const sort = useSort(shown, ACTIVITY_SORT, { dir: 'desc', key: 'merged' })
  const maxes = COUNT_COLUMNS.map((col) =>
    shown.reduce((m, r) => Math.max(m, col.pick(r)), 0),
  )
  const totals = COUNT_COLUMNS.map((col) =>
    shown.reduce((s, r) => s + col.pick(r), 0),
  )
  const memberName = (login: string) => {
    const r = rows.find((x) => x.login === login)
    return r?.display_name ?? login
  }
  const message = loading ? null : error ? (
    <span className="text-danger">
      Failed to load PR activity.{' '}
      <Button
        className="h-auto p-0 text-sm"
        onClick={() => void refetch()}
        variant="link"
      >
        Retry
      </Button>
    </span>
  ) : rows.length === 0 ? (
    `No pull request activity since ${appliedSince}.`
  ) : shown.length === 0 ? (
    'No members match these filters.'
  ) : null
  return (
    <Table aria-label="PR activity by member">
      <TableHeader>
        <TableRow className="hover:bg-transparent">
          <TableHead aria-sort={sort.ariaSort('member')} className="px-[18px]">
            {headerWithFilter(
              <SortButton column="member" sort={sort}>
                Member
              </SortButton>,
              facet('member', 'member', memberName),
            )}
          </TableHead>
          {COUNT_COLUMNS.map((col, c) => (
            <TableHead
              aria-sort={sort.ariaSort(col.key)}
              className={`w-32 ${countCellX(c)} text-right`}
              key={col.key}
            >
              <SortButton column={col.key} sort={sort}>
                {col.label}
              </SortButton>
            </TableHead>
          ))}
        </TableRow>
      </TableHeader>
      <TableBody>
        {loading && <ActivityRowsSkeleton />}
        {message && (
          <TableRow className="hover:bg-transparent">
            <TableCell
              className="text-tertiary py-10 text-center text-sm"
              colSpan={COUNT_COLUMNS.length + 1}
            >
              {message}
            </TableCell>
          </TableRow>
        )}
        {!loading &&
          !error &&
          sort.sorted.map((row) => (
            <TableRow key={row.login}>
              <TableCell className="px-[18px] py-2.5">
                <UserIdentity
                  actor={row.login}
                  displayName={row.display_name}
                  email={row.email}
                  size="small"
                />
              </TableCell>
              {COUNT_COLUMNS.map((col, c) => (
                <TableCell className={`${countCellX(c)} py-2.5`} key={col.key}>
                  <CountCell
                    max={maxes[c]}
                    tone={col.tone}
                    value={col.pick(row)}
                  />
                </TableCell>
              ))}
            </TableRow>
          ))}
      </TableBody>
      {!loading && !error && shown.length > 0 && (
        <TableFooter className="bg-transparent">
          <TableRow className="hover:bg-transparent">
            <TableCell className="text-secondary px-[18px] py-3 text-xs font-medium tracking-wide uppercase">
              Total ({formatCount(shown.length)})
            </TableCell>
            {COUNT_COLUMNS.map((col, c) => (
              <TableCell
                className={`text-primary ${countCellX(c)} py-3 text-right font-mono text-xs tabular-nums`}
                key={col.key}
              >
                {formatCount(totals[c])}
              </TableCell>
            ))}
          </TableRow>
        </TableFooter>
      )}
    </Table>
  )
}

/** Apply the chosen `since`; refetch directly when it is unchanged. */
function applySince(
  since: string,
  appliedSince: string,
  setAppliedSince: (value: string) => void,
  refetch: () => Promise<unknown>,
) {
  if (since === appliedSince) {
    void refetch()
  } else {
    setAppliedSince(since)
  }
}

/** Number with a tinted bar sized to its share of the column max. */
function CountCell({
  max,
  tone,
  value,
}: {
  max: number
  tone: CountTone
  value: number
}) {
  const pct = max > 0 ? (value / max) * 100 : 0
  return (
    <div className="relative flex h-6 items-center justify-end">
      {value > 0 ? (
        <div
          className={`absolute inset-y-0 left-0 rounded-sm ${TONE_BACKGROUNDS[tone]}`}
          style={{ width: `${pct}%` }}
        />
      ) : null}
      <span
        className={`relative z-10 px-2 font-mono text-xs tabular-nums ${
          value > 0 ? 'text-primary' : 'text-tertiary'
        }`}
      >
        {formatCount(value)}
      </span>
    </div>
  )
}

/** Horizontal padding for a count column; the last one hugs the edge. */
function countCellX(index: number): string {
  return index === COUNT_COLUMNS.length - 1 ? 'px-[18px]' : 'px-4'
}

/** Default report window: 30 days back from today. */
function defaultSince(): string {
  return isoDaysAgo(30)
}

function exportCsv(rows: PRActivityRow[], appliedSince: string) {
  downloadCsv(
    `pr-activity-${appliedSince}.csv`,
    ['Member', 'Login', 'Email', ...COUNT_COLUMNS.map((c) => c.label)],
    rows.map((r) => [
      r.display_name ?? r.login,
      r.login,
      r.email ?? '',
      ...COUNT_COLUMNS.map((c) => c.pick(r)),
    ]),
  )
}

/** YYYY-MM-DD for a date `days` before today (local time). */
function isoDaysAgo(days: number): string {
  const d = new Date()
  d.setDate(d.getDate() - days)
  const year = d.getFullYear()
  const month = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

function StatusText({
  data,
  error,
  isFetching,
}: {
  data?: PRActivityResponse
  error: unknown
  isFetching: boolean
}) {
  if (isFetching) return <>Fetching…</>
  if (error) return <>Failed to load activity.</>
  if (data)
    return (
      <>{`Done — ${plural(data.members, { one: '# member', other: '# members' })}.`}</>
    )
  return null
}

function Toolbar({
  appliedSince,
  data,
  error,
  isFetching,
  onSinceChange,
  orgSlug,
  refetch,
  rows,
  setAppliedSince,
  since,
}: {
  appliedSince: string
  data?: PRActivityResponse
  error: unknown
  isFetching: boolean
  onSinceChange: (value: string) => void
  orgSlug: string
  refetch: () => Promise<unknown>
  rows: PRActivityRow[]
  setAppliedSince: (value: string) => void
  since: string
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Label className="text-secondary text-sm" htmlFor="pr-activity-since">
        Since
      </Label>
      <DatePicker
        id="pr-activity-since"
        onChange={onSinceChange}
        required
        value={since}
      />
      <Button
        disabled={!orgSlug || isFetching}
        onClick={() =>
          applySince(since, appliedSince, setAppliedSince, refetch)
        }
        size="sm"
      >
        <RefreshCw className={isFetching ? 'animate-spin' : ''} />
        Fetch activity
      </Button>
      <span className="text-tertiary ml-auto text-xs">
        <StatusText data={data} error={error} isFetching={isFetching} />
      </span>
      <Button
        disabled={rows.length === 0}
        onClick={() => exportCsv(rows, appliedSince)}
        size="sm"
        variant="outline"
      >
        <Download />
        Download CSV
      </Button>
    </div>
  )
}

function useOrgSlug(): string {
  const { selectedOrganization } = useOrganization()
  return selectedOrganization?.slug ?? ''
}

function usePRActivity(orgSlug: string, since: string) {
  const query = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getPRActivity(orgSlug, since, signal),
    queryKey: ['prActivity', orgSlug, since],
    staleTime: 60_000,
  })
  return {
    ...query,
    loading: query.isFetching && !query.data,
    rows: query.data?.rows ?? [],
  }
}
