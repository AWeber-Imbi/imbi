import { daysSince, weekBuckets } from './overviewMath'
import { usePendingDeploys } from './queries'
import { Empty, Panel } from './ui'

/** Merged agent PRs that no terminal environment has, by age. */
export function UnshippedMerges({ orgSlug }: { orgSlug: string }) {
  const { agents, mine } = usePendingDeploys(orgSlug, true)
  if (!agents.data) return null
  const prs = agents.data.data
  const total = agents.data.total ?? prs.length
  const now = agents.dataUpdatedAt
  const yours = mine.data?.github_identity_missing
    ? 'connect GitHub to count yours'
    : mine.data
      ? `${mine.data.total ?? mine.data.data.length} of yours`
      : null
  return (
    <Panel
      note={[`${total} agent PRs`, yours].filter(Boolean).join(', ')}
      title="Merged, not in production"
    >
      {total === 0 ? (
        <Empty>Every merged agent PR is in production.</Empty>
      ) : (
        <>
          <Histogram
            buckets={weekBuckets(
              prs.map((p) => p.merged_at),
              now,
            )}
          />
          {prs.length < total && (
            <p className="text-tertiary text-xs">
              The chart counts the oldest {prs.length} of {total}.
            </p>
          )}
          <ul className="flex flex-col gap-1 text-[13px]">
            {prs.slice(0, 4).map((p) => (
              <li className="truncate" key={p.pr_id}>
                <span className="text-danger inline-block w-9 font-medium tabular-nums">
                  {daysSince(p.merged_at, now)}d
                </span>
                <a
                  className="text-secondary font-mono text-xs hover:underline"
                  href={p.url}
                  rel="noreferrer"
                  target="_blank"
                >
                  {prRef(p.url, p.pr_number)}
                </a>{' '}
                {p.title}
              </li>
            ))}
          </ul>
        </>
      )}
    </Panel>
  )
}

function Histogram({ buckets }: { buckets: number[] }) {
  const max = Math.max(1, ...buckets)
  return (
    <figure className="m-0">
      <svg
        aria-label={`Agent PRs by weeks since merge: ${buckets.join(', ')}`}
        height={74}
        role="img"
        viewBox="0 0 216 74"
        width={216}
      >
        {buckets.map((v, i) => {
          const bh = (v / max) * 44
          return (
            <g key={i}>
              <rect
                fill="var(--ds-border-primary)"
                height={bh}
                width={28}
                x={i * 36 + 4}
                y={56 - bh}
              />
              <text
                fill="var(--ds-text-secondary)"
                fontSize={10}
                textAnchor="middle"
                x={i * 36 + 18}
                y={52 - bh}
              >
                {v}
              </text>
              <text
                fill="var(--ds-text-tertiary)"
                fontSize={10}
                textAnchor="middle"
                x={i * 36 + 18}
                y={68}
              >
                {i === 5 ? '5+' : i}
              </text>
            </g>
          )
        })}
        <path
          d="M0 56.5H216"
          stroke="var(--ds-text-tertiary)"
          strokeWidth={0.5}
        />
      </svg>
      <figcaption className="text-tertiary text-xs">
        PRs by weeks since merge
      </figcaption>
    </figure>
  )
}

/** `repo#123` from a GitHub pull request URL. */
function prRef(url: string, n: number): string {
  const [, , , , repo] = url.split('/')
  return `${repo ?? ''}#${n}`
}
