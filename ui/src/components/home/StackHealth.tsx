import { MONTH_NAMES, type TeamHealthRow, teamHealthRows } from './overviewMath'
import { useTeamHealth } from './queries'
import { Panel } from './ui'

const x = (score: number) => 8 + (score / 100) * 240

/** Average score by team now, and last month against the month before. */
export function StackHealth({ orgSlug }: { orgSlug: string }) {
  const { month, monthly, rollup, teams } = useTeamHealth(orgSlug, true)
  if (!rollup.data || !monthly.data || !teams.data) return null
  const rows = teamHealthRows(rollup.data, monthly.data, teams.data)
  if (rows.length === 0) return null
  const cur = MONTH_NAMES[month - 1]
  const prev = MONTH_NAMES[(month + 10) % 12]
  const short = cur.slice(0, 3)
  const head = 'text-overline text-tertiary py-1.5 font-medium uppercase'
  return (
    <Panel
      note={`Now: the average of every project's latest score. Arrow: ${prev} to ${cur}, projects scored that month. Ticks at 70, 80 and 90.`}
      title="Stack health score by team"
    >
      <div className="overflow-x-auto">
        <table className="w-full min-w-[800px] border-collapse text-sm">
          <thead>
            <tr className="border-border border-b text-left">
              <th className={head}>Team</th>
              <th className={`${head} text-right`}>Now</th>
              <th className={`${head} pl-4`}>
                <span className="sr-only">
                  {prev} to {cur}
                </span>
              </th>
              <th className={`${head} text-right`}>{short} change</th>
              <th className={`${head} text-right`}>Scored in {short}</th>
              <th className={`${head} text-right`}>Last scored</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const change =
                r.cur != null && r.prev != null ? r.cur - r.prev : null
              return (
                <tr
                  className="border-border border-b last:border-b-0"
                  key={r.key}
                >
                  <td className="py-1.5 font-medium">{r.name}</td>
                  <td
                    className={`py-1.5 text-right font-medium tabular-nums ${tier(r.now)}`}
                  >
                    {r.now.toFixed(1)}
                  </td>
                  <td className="py-1.5 pl-4">
                    <Arrow row={r} />
                  </td>
                  <td
                    className={`py-1.5 text-right font-medium tabular-nums ${
                      change == null
                        ? 'text-tertiary'
                        : change >= 0
                          ? 'text-success'
                          : 'text-danger'
                    }`}
                  >
                    {change == null
                      ? ''
                      : `${change >= 0 ? '+' : '−'}${Math.abs(change).toFixed(1)}`}
                  </td>
                  <td className="text-secondary py-1.5 text-right tabular-nums">
                    {r.count ?? ''}
                  </td>
                  <td
                    className={`py-1.5 text-right tabular-nums ${
                      r.cur == null
                        ? 'text-danger font-medium'
                        : 'text-tertiary'
                    }`}
                  >
                    {shortDate(r.last)}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </Panel>
  )
}

function Arrow({ row }: { row: TeamHealthRow }) {
  const { cur, prev } = row
  const both = cur != null && prev != null
  const color = !both
    ? 'var(--ds-text-tertiary)'
    : cur >= prev
      ? 'var(--ds-text-success)'
      : 'var(--ds-text-danger)'
  const dir = both && cur < prev ? -1 : 1
  return (
    <svg
      aria-label={
        both
          ? `${row.name}: ${prev.toFixed(1)} to ${cur.toFixed(1)}`
          : cur != null
            ? `${row.name}: ${cur.toFixed(1)}, no score the month before`
            : `${row.name}: not scored last month`
      }
      height={20}
      role="img"
      viewBox="0 0 256 20"
      width={256}
    >
      <path d="M8 10.5H248" stroke="var(--ds-border-tertiary)" />
      <path
        d="M176 6V15M200 6V15M224 6V15"
        stroke="var(--ds-border-secondary)"
      />
      {both && Math.abs(x(cur) - x(prev)) > 6 && (
        <path
          d={`M${x(prev)} 10.5H${x(cur) - dir * 5}`}
          stroke={color}
          strokeWidth={2}
        />
      )}
      {both && <path d={`M${x(cur)} 10.5l${-dir * 6} -4v8z`} fill={color} />}
      {!both && cur != null && (
        <circle cx={x(cur)} cy={10.5} fill="var(--ds-text-primary)" r={3} />
      )}
    </svg>
  )
}

function shortDate(at: null | string): string {
  if (!at) return '—'
  return new Date(at).toLocaleDateString('en-US', {
    day: 'numeric',
    month: 'short',
  })
}

function tier(score: number): string {
  if (score >= 80) return 'text-success'
  if (score >= 70) return 'text-warning'
  return 'text-danger'
}
