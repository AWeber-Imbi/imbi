import { describe, expect, it } from 'vitest'

import { projectMetaLine } from '../projectMeta'

describe('projectMetaLine', () => {
  it('joins types, team and the open PR count', () => {
    expect(projectMetaLine(['API'], 'Conversions', 12)).toBe(
      'API · Conversions · 12 open PRs',
    )
    expect(projectMetaLine(['API', 'Consumer'], 'DBA', 1)).toBe(
      'API · Consumer · DBA · 1 open PR',
    )
  })

  it('leaves out the count with no PR source, and ends open while loading', () => {
    expect(projectMetaLine([], 'DBA', null)).toBe('DBA')
    expect(projectMetaLine(['API'], 'DBA', 'loading')).toBe('API · DBA · ')
  })
})
