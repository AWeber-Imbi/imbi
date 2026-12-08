import type { ReactNode } from 'react'

import { ArrowDown } from 'lucide-react'

import type { AttributeContribution } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { formatFieldKey } from '@/lib/project-field-formatting'
import type { ScoringPolicy } from '@/types'

/** A score contribution with the points it earns and could earn. */
export interface ScoredContribution {
  atMax: boolean
  contribution: AttributeContribution
  /** Points the policy gives now. */
  earned: number
  /** Points of the policy at a score of 100: weight ÷ total weight. */
  full: number
  /** Points still available: the best score minus what it gives now. */
  gain: number
}

interface HealthCardProps {
  contributions: AttributeContribution[]
  /** Scrolls to the field (or links row) that a contribution scores. */
  onShowField: (c: AttributeContribution) => void
  /** Policies by slug, for the "Update to X" text when no hint is set. */
  policies: Map<string, ScoringPolicy>
  score: null | number | undefined
  /** The 30-day trend sentence. */
  trend: ReactNode
}

/** Points with one decimal, without a trailing ".0". */
export function fmtPts(points: number): string {
  return String(Math.round(points * 10) / 10)
}

/**
 * Health & compliance: the score as a ring, the points still available,
 * one card per policy below its best score, and how points are counted.
 */
export function HealthCard({
  contributions,
  onShowField,
  policies,
  score,
  trend,
}: HealthCardProps) {
  const scored = scoreContributions(contributions)
  const toImprove = scored
    .filter((s) => !s.atMax && s.gain > 0)
    .sort((a, b) => b.gain - a.gain)
  const available = toImprove.reduce((sum, s) => sum + s.gain, 0)
  const totalWeight = contributions.reduce((sum, c) => sum + c.weight, 0)
  return (
    <Card>
      <CardHeader>
        <CardTitle>Health &amp; compliance</CardTitle>
      </CardHeader>
      <CardContent className="flex flex-col gap-5">
        <div className="flex items-center gap-4">
          <ScoreRing score={score} />
          <div className="min-w-0">
            {toImprove.length > 0 ? (
              <p className="text-primary text-[15px] font-medium">
                <span className="text-danger">{fmtPts(available)} pts</span>{' '}
                available from {toImprove.length}{' '}
                {toImprove.length === 1 ? 'fix' : 'fixes'}
              </p>
            ) : (
              <p className="text-primary text-[15px] font-medium">
                Every policy is at its best score
              </p>
            )}
            <div className="text-secondary text-sm">{trend}</div>
          </div>
        </div>
        {toImprove.length > 0 && (
          <section className="flex flex-col gap-2.5">
            <h3 className="text-tertiary text-[11px] font-semibold tracking-wider uppercase">
              To improve
            </h3>
            {toImprove.map((s) => (
              <ImproveCard
                key={s.contribution.policy_slug}
                onShowField={onShowField}
                policy={policies.get(s.contribution.policy_slug)}
                scored={s}
              />
            ))}
          </section>
        )}
        {contributions.length > 0 && (
          <p className="border-tertiary text-tertiary border-t pt-3 text-xs">
            {contributions.length} scored{' '}
            {contributions.length === 1 ? 'policy' : 'policies'},{' '}
            {scored.filter((s) => s.atMax).length} at maximum. Points = policy
            weight ÷ {totalWeight} total weight.
          </p>
        )}
      </CardContent>
    </Card>
  )
}

/**
 * The "Update to X" text for an attribute policy below its best score,
 * from the policy's score map. Null when there is no better value.
 */
export function recommendation(
  c: AttributeContribution,
  policy: ScoringPolicy | undefined,
): null | string {
  if (c.hint) return c.hint
  if (!policy || policy.category !== 'attribute') return null
  const map = policy.value_score_map ?? policy.range_score_map
  if (!map) return null
  const better = Object.entries(map)
    .filter(([, s]) => s > c.mapped_score)
    .sort((a, b) => b[1] - a[1])
  if (better.length === 0) return null
  const top = better.filter(([, s]) => s === better[0][1]).map(([v]) => v)
  if (!policy.value_score_map) return `Update to reach ${top[0]}`
  if (top.length === 1) return `Update to ${top[0]}`
  return `Update to ${top.slice(0, -1).join(', ')} or ${top[top.length - 1]}`
}

/** Points earned and available for each contribution. */
export function scoreContributions(
  contributions: AttributeContribution[],
): ScoredContribution[] {
  const total = contributions.reduce((sum, c) => sum + c.weight, 0)
  return contributions.map((c) => {
    const full = total > 0 ? (c.weight / total) * 100 : 0
    const best = total > 0 ? (c.weight / total) * c.max_score : 0
    const atMax =
      c.category === 'condition'
        ? c.condition_result === true
        : c.mapped_score >= c.max_score
    return {
      atMax,
      contribution: c,
      earned: c.weighted_contribution,
      full,
      gain: atMax ? 0 : Math.max(0, best - c.weighted_contribution),
    }
  })
}

/** Whether the page has a row to scroll to for `c`. */
function canShow(c: AttributeContribution): boolean {
  return (
    !!c.link_slug ||
    ((c.category === 'attribute' || c.category === 'presence') &&
      !!c.attribute_name)
  )
}

function currentState(
  c: AttributeContribution,
  policy: ScoringPolicy | undefined,
): string {
  if (c.category === 'condition') {
    return policy?.description || 'Condition not met'
  }
  if (c.link_slug) return `No ${c.link_slug} link`
  if (c.value == null || c.value === '') return 'Not set'
  if (typeof c.value === 'boolean') {
    return `Currently ${c.value ? 'True' : 'False'}`
  }
  return `Currently ${String(c.value)}`
}

function ImproveCard({
  onShowField,
  policy,
  scored,
}: {
  onShowField: (c: AttributeContribution) => void
  policy: ScoringPolicy | undefined
  scored: ScoredContribution
}) {
  const c = scored.contribution
  const title =
    c.category === 'condition' || !c.attribute_name
      ? policy?.name || formatFieldKey(c.policy_slug)
      : formatFieldKey(c.attribute_name)
  const advice = recommendation(c, policy)
  return (
    <div className="border-danger/40 bg-danger rounded-lg border px-4 py-3">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-primary text-sm font-semibold">{title}</p>
          <p className="text-secondary text-[13px]">
            {currentState(c, policy)}
          </p>
          {advice && <p className="text-secondary text-[13px]">{advice}</p>}
        </div>
        <span className="text-danger shrink-0 font-mono text-sm font-semibold tabular-nums">
          +{fmtPts(scored.gain)}
        </span>
      </div>
      {canShow(c) && (
        <Button
          className="text-amber-text mt-2 h-auto gap-1 p-0 text-[13px] [&_svg]:size-3"
          onClick={() => onShowField(c)}
          variant="link"
        >
          Show field <ArrowDown />
        </Button>
      )}
    </div>
  )
}

function ScoreRing({ score }: { score: null | number | undefined }) {
  const value = score == null ? null : Math.round(score)
  const r = 26
  const circumference = 2 * Math.PI * r
  const tone =
    value == null
      ? 'text-tertiary'
      : value >= 80
        ? 'text-success'
        : value >= 70
          ? 'text-warning'
          : 'text-danger'
  return (
    <div className={`relative size-16 shrink-0 ${tone}`}>
      <svg
        aria-hidden="true"
        className="size-16 -rotate-90"
        viewBox="0 0 64 64"
      >
        <circle
          className="text-danger opacity-30"
          cx="32"
          cy="32"
          fill="none"
          r={r}
          stroke="currentColor"
          strokeWidth="6"
        />
        {value != null && (
          <circle
            cx="32"
            cy="32"
            fill="none"
            r={r}
            stroke="currentColor"
            strokeDasharray={`${(value / 100) * circumference} ${circumference}`}
            strokeWidth="6"
          />
        )}
      </svg>
      <span
        aria-label={value == null ? 'No score' : `Score ${value}`}
        className="absolute inset-0 flex items-center justify-center text-xl font-semibold"
        role="img"
      >
        {value ?? '—'}
      </span>
    </div>
  )
}
