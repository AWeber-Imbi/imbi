import { describe, expect, it } from 'vitest'

import {
  type Action,
  errorsByPlace,
  moveAction,
  newAction,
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
})
