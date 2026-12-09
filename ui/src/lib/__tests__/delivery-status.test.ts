import { describe, expect, it } from 'vitest'

import {
  deliveryStatuses,
  lastTerminalDeploy,
  type PipelineProject,
} from '../delivery-status'

const env = (slug: string) => ({ name: slug, slug, sort_order: 0 })

function project(fields: Partial<PipelineProject> = {}): PipelineProject {
  return {
    current_releases: {},
    drift_pairs: [],
    environments: [env('staging'), env('production')],
    latest_deployments: {},
    release_drifted: false,
    ...fields,
  } as PipelineProject
}

describe('deliveryStatuses', () => {
  it('has none for a project at rest', () => {
    expect(deliveryStatuses(project())).toEqual([])
  })

  it('gives every status that applies', () => {
    const p = project({
      drift_pairs: [
        { base: env('production'), head: env('staging'), oldest: null },
      ],
      held_environments: ['production'],
      latest_deployments: {
        production: { deployed_at: 'x', status: 'in_progress' },
        staging: { deployed_at: 'x', status: 'rolled_back' },
      },
    } as Partial<PipelineProject>)
    expect(deliveryStatuses(p)).toEqual([
      'ready',
      'deploying',
      'failed',
      'held',
    ])
  })

  it('counts a needed release as ready', () => {
    expect(deliveryStatuses(project({ release_drifted: true }))).toEqual([
      'ready',
    ])
  })
})

describe('lastTerminalDeploy', () => {
  it('reads only the terminal environments', () => {
    const p = project({
      current_releases: {
        production: { deployed_at: '2026-12-01T00:00:00Z' },
        staging: { deployed_at: '2026-12-07T00:00:00Z' },
      },
    })
    expect(lastTerminalDeploy(p, ['production'])).toEqual({
      at: '2026-12-01T00:00:00Z',
      inProgress: false,
    })
  })

  it('marks a deploy in flight', () => {
    const p = project({
      latest_deployments: {
        production: { deployed_at: 'x', status: 'pending' },
      },
    } as Partial<PipelineProject>)
    expect(lastTerminalDeploy(p, ['production'])).toEqual({
      at: null,
      inProgress: true,
    })
  })
})
