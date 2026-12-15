import type { ReactNode } from 'react'

import { ArrowDown } from 'lucide-react'

import type { AttributeContribution } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { ScoreBadge } from '@/components/ui/score-badge'
import { Sk } from '@/components/ui/skeleton'
import { plural } from '@/lib/plural'
import { formatFieldKey } from '@/lib/project-field-formatting'
import type { ScoringPolicy } from '@/types'

import { CardBar, CardBarLink } from './CardBar'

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
  /** The score breakdown; undefined when the API gives none. */
  contributions: AttributeContribution[] | undefined
  /** Scrolls to the field (or links row) that a contribution scores. */
  onShowField: (c: AttributeContribution) => void
  /** Policies by slug, for the "Update to X" text when no hint is set. */
  policies: Map<string, ScoringPolicy>
  /** Where "View policies" goes; no link when not given. */
  policiesHref?: string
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
  contributions: given,
  onShowField,
  policies,
  policiesHref,
  score,
  trend,
}: HealthCardProps) {
  const contributions = given ?? []
  const scored = scoreContributions(contributions)
  const toImprove = scored
    .filter((s) => !s.atMax && s.gain > 0)
    .sort((a, b) => b.gain - a.gain)
  const available = toImprove.reduce((sum, s) => sum + s.gain, 0)
  const totalWeight = contributions.reduce((sum, c) => sum + c.weight, 0)
  return (
    <Card>
      <CardBar title="Health">
        {policiesHref && (
          <CardBarLink to={policiesHref}>View policies</CardBarLink>
        )}
      </CardBar>
      <CardContent className="flex flex-col gap-5 pt-5">
        <div className="flex items-center gap-4">
          <ScoreBadge score={score} size="md" />
          <div className="flex min-w-0 flex-col gap-0.5">
            {given === undefined ? (
              <p className="text-primary text-sm font-medium">
                The score breakdown is not available
              </p>
            ) : toImprove.length > 0 ? (
              <p className="text-primary text-sm font-medium">
                <span className="text-danger">{fmtPts(available)} pts</span>{' '}
                available from{' '}
                {plural(toImprove.length, { one: '# fix', other: '# fixes' })}
              </p>
            ) : (
              <p className="text-primary text-sm font-medium">
                Every policy is at its best score
              </p>
            )}
            {contributions.length > 0 && (
              <p className="text-tertiary text-xs">
                {scored.filter((s) => s.atMax).length} of{' '}
                {plural(contributions.length, {
                  one: '# scored policy',
                  other: '# scored policies',
                })}{' '}
                at maximum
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
            Points = policy weight ÷ {totalWeight} total weight.
          </p>
        )}
      </CardContent>
    </Card>
  )
}

/** The Health card while the score breakdown loads: same header and size. */
export function HealthCardSkeleton({
  policiesHref,
}: {
  policiesHref?: string
}) {
  return (
    <Card>
      <CardBar title="Health">
        {policiesHref && (
          <CardBarLink to={policiesHref}>View policies</CardBarLink>
        )}
      </CardBar>
      <CardContent className="flex flex-col gap-5 pt-5">
        <div className="flex items-center gap-4">
          <Sk circle h={48} w={48} />
          <div className="flex min-w-0 flex-col gap-1.5">
            <Sk h={14} w={200} />
            <Sk h={12} w={160} />
          </div>
        </div>
        <div className="border-tertiary border-t pt-3">
          <Sk h={12} w="70%" />
        </div>
      </CardContent>
    </Card>
  )
}

/** Points earned and available for each contribution. */
export function scoreContributions(
  contributions: AttributeContribution[],
): ScoredContribution[] {
  const total = contributions.reduce((sum, c) => sum + c.weight, 0)
  return contributions.map((c) => {
    const full = total > 0 ? (c.weight / total) * 100 : 0
    const best = total > 0 ? (c.weight / total) * c.max_score : 0
    // A condition can score 0 when true: compare the mapped score.
    const atMax = c.mapped_score >= c.max_score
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
    return (
      policy?.description ||
      (c.condition_result ? 'Condition met' : 'Condition not met')
    )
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

/**
 * The "Update to X" text for an attribute policy below its best score,
 * from the policy's score map. Null when there is no better value.
 */
function recommendation(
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
