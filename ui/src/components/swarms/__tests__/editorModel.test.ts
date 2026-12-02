import { describe, expect, it } from 'vitest'

import {
  type Action,
  errorsByPlace,
  moveAction,
  newAction,
  replaceAction,
  withStage,
} from '../editorModel'

const a = (name: string, stage?: Action['stage']): Action => ({
  name,
  stage,
  type: 'shell',
})

describe('editorModel', () => {
  it('places errors by section and action', () => {
    const { actions, sections } = errorsByPlace([
      'actions.1.command: Field required',
      'git.branch: bad',
      'name: Field required',
    ])
    expect(actions.get(1)).toEqual(['actions.1.command: Field required'])
    expect(sections.get('repository')).toEqual(['git.branch: bad'])
    expect(sections.get('settings')).toEqual(['name: Field required'])
  })

  it('moves an action within its stage only', () => {
    const list = [a('a'), a('h', 'on_error'), a('b')]
    expect(moveAction(list, 2, -1).map((x) => x.name)).toEqual(['b', 'h', 'a'])
    expect(moveAction(list, 1, -1)).toBe(list)
  })

  it('names a new action uniquely', () => {
    expect(newAction('shell', [a('shell-1')]).name).toBe('shell-2')
  })

  it('keeps on_error references valid', () => {
    const list = [{ ...a('a'), on_error: 'h' }, a('h', 'on_error')]
    const renamed = replaceAction(list, 1, a('h2', 'on_error'))
    expect(renamed[0].on_error).toBe('h2')
    expect(replaceAction(list, 1)).toEqual([{ ...a('a'), on_error: null }])
    expect(replaceAction(list, 1, a('h'))[0].on_error).toBeNull()
  })

  it('removes the fields that a stage does not accept', () => {
    const handler = withStage(
      {
        ...a('x'),
        commit_message: 'm',
        ignore_errors: true,
        on_error: 'h',
        trailers: { 'Co-Authored-By': 'x' },
      },
      'on_error',
    )
    expect(handler).toEqual({ ...a('x', 'on_error'), committable: false })
    expect(
      withStage({ ...handler, recovery_behavior: 'retry' }, 'primary'),
    ).toEqual(a('x', 'primary'))
    const commit = { commit_message: 'm', trailers: { T: 'v' } }
    expect(withStage({ ...a('x'), ...commit }, 'followup')).toEqual({
      ...a('x', 'followup'),
      ...commit,
    })
  })
})
