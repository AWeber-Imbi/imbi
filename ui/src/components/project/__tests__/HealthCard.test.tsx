import { describe, expect, it, vi } from 'vitest'

import type { AttributeContribution } from '@/api/endpoints'
import { render, screen } from '@/test/utils'

import {
  HealthCard,
  HealthCardSkeleton,
  scoreContributions,
} from '../HealthCard'

const contribution = (slug: string, score: number): AttributeContribution => ({
  attribute_name: slug,
  mapped_score: score,
  max_score: 100,
  policy_slug: slug,
  value: 'x',
  weight: 1,
  weighted_contribution: score / 2,
})

function renderCard(policiesHref?: string) {
  return render(
    <HealthCard
      contributions={[contribution('a', 100), contribution('b', 100)]}
      onShowField={vi.fn()}
      policies={new Map()}
      policiesHref={policiesHref}
      score={100}
      trend={null}
    />,
  )
}

describe('HealthCard', () => {
  it('shows the score, the count at maximum and the policies link', () => {
    renderCard('/settings/organization/scoring-policies')
    expect(
      screen.getByRole('heading', { level: 3, name: 'Health' }),
    ).toBeInTheDocument()
    expect(screen.getByText('100')).toBeInTheDocument()
    expect(
      screen.getByText('Every policy is at its best score'),
    ).toBeInTheDocument()
    expect(
      screen.getByText('2 of 2 scored policies at maximum'),
    ).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'View policies' })).toHaveAttribute(
      'href',
      '/settings/organization/scoring-policies',
    )
  })

  it('has no policies link for a user who cannot read policies', () => {
    renderCard()
    expect(screen.queryByRole('link', { name: 'View policies' })).toBeNull()
  })

  it('has a skeleton with the same header', () => {
    render(<HealthCardSkeleton />)
    expect(
      screen.getByRole('heading', { level: 3, name: 'Health' }),
    ).toBeInTheDocument()
  })

  it('does not claim a maximum when the breakdown is absent', () => {
    render(
      <HealthCard
        contributions={undefined}
        onShowField={vi.fn()}
        policies={new Map()}
        score={40}
        trend={null}
      />,
    )
    expect(
      screen.getByText('The score breakdown is not available'),
    ).toBeInTheDocument()
    expect(screen.queryByText('Every policy is at its best score')).toBeNull()
  })

  it('treats a true condition that scores 0 as below maximum', () => {
    const [scored] = scoreContributions([
      {
        ...contribution('c', 0),
        category: 'condition',
        condition_result: true,
      },
    ])
    expect(scored.atMax).toBe(false)
    expect(scored.gain).toBe(100)
  })
})
