import { useState } from 'react'

import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import { CasesField } from '../CasesField'
import type { ConditionCase } from '../conditions'

const OPERATORS = [
  { label: 'equals', value: 'equals' },
  { label: 'is empty', value: 'is_empty' },
]

function conditionCase(a: unknown, label?: string): ConditionCase {
  return {
    conditions: [{ a, b: 'x', operator: 'equals' }],
    label,
    match: 'all',
  }
}

function renderCases(cases: unknown[], outgoingPorts: number[] = []) {
  const onChange = vi.fn()
  const onPortsChange = vi.fn()
  function Harness() {
    const [params, setParams] = useState<Record<string, unknown>>({
      cases,
      mode: 'case',
    })
    return (
      <CasesField
        id="cases"
        label="Cases"
        onChange={(next) => {
          setParams({ ...params, cases: next })
          onChange(next)
        }}
        onPortsChange={(next, mapping) => {
          setParams(next)
          onPortsChange(next, mapping)
        }}
        operators={OPERATORS}
        outgoingPorts={outgoingPorts}
        params={params}
        references={[]}
      />
    )
  }
  render(<Harness />)
  return { onChange, onPortsChange }
}

describe('CasesField', () => {
  it('adds a case before the No match port', () => {
    const { onPortsChange } = renderCases([conditionCase('a')])
    fireEvent.click(screen.getByRole('button', { name: 'Add case' }))
    expect(onPortsChange).toHaveBeenCalledWith(expect.anything(), [0, 2])
    expect(screen.getByLabelText('Case 2 label')).toBeInTheDocument()
  })

  it('shows a case that is not an object as a blank case', () => {
    renderCases([null])
    expect(screen.getByLabelText('Case 1 label')).toHaveValue('')
    expect(
      screen.getByRole('group', { name: 'Case 1 conditions' }),
    ).toBeInTheDocument()
  })

  it('limits a label to the length the API takes', () => {
    renderCases([conditionCase('a')])
    expect(screen.getByLabelText('Case 1 label')).toHaveAttribute(
      'maxlength',
      '40',
    )
  })

  it('disables Add case at twenty cases', () => {
    renderCases(Array.from({ length: 20 }, (_, index) => conditionCase(index)))
    expect(screen.getByRole('button', { name: 'Add case' })).toBeDisabled()
  })

  it('cannot remove the only case', () => {
    renderCases([conditionCase('a')])
    expect(screen.getByRole('button', { name: 'Remove case 1' })).toBeDisabled()
  })

  it('removes a case and drops its port', () => {
    const { onPortsChange } = renderCases([
      conditionCase('a'),
      conditionCase('b'),
    ])
    fireEvent.click(screen.getByRole('button', { name: 'Remove case 1' }))
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
    expect(onPortsChange).toHaveBeenCalledWith(
      { cases: [conditionCase('b')], mode: 'case' },
      [null, 0, 1],
    )
  })

  it('removes an empty case without a connection at once', () => {
    const empty = {
      conditions: [{ a: '', b: '', operator: 'equals' }],
      match: 'all',
    }
    const { onPortsChange } = renderCases([conditionCase('a'), empty], [0])
    fireEvent.click(screen.getByRole('button', { name: 'Remove case 2' }))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(onPortsChange).toHaveBeenCalledWith(
      { cases: [conditionCase('a')], mode: 'case' },
      [0, null, 1],
    )
  })

  it('names the conditions and connection a removal loses', () => {
    const { onPortsChange } = renderCases(
      [conditionCase('a'), conditionCase('b', 'Prod')],
      [1, 2],
    )
    fireEvent.click(screen.getByRole('button', { name: 'Remove case 2' }))
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Removing Prod removes the label Prod, 1 condition and 1 connection.',
    )
    expect(onPortsChange).not.toHaveBeenCalled()
  })

  it('asks before removing a labeled case with no conditions', () => {
    const { onPortsChange } = renderCases([
      conditionCase('a'),
      { conditions: [], label: ' Prod ', match: 'all' },
    ])
    fireEvent.click(screen.getByRole('button', { name: 'Remove case 2' }))
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Removing Prod removes the label Prod.',
    )
    expect(onPortsChange).not.toHaveBeenCalled()
  })

  it('keeps the case when its removal is cancelled', () => {
    const { onPortsChange } = renderCases(
      [conditionCase('a'), { conditions: [], match: 'all' }],
      [1],
    )
    fireEvent.click(screen.getByRole('button', { name: 'Remove case 2' }))
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Removing Case 2 removes 1 connection.',
    )
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Case 2 label')).toBeInTheDocument()
    expect(onPortsChange).not.toHaveBeenCalled()
  })

  it('moves a case up and its port with it', () => {
    const { onPortsChange } = renderCases([
      conditionCase('a'),
      conditionCase('b'),
    ])
    fireEvent.click(screen.getByRole('button', { name: 'Move case 2 up' }))
    expect(onPortsChange).toHaveBeenCalledWith(
      { cases: [conditionCase('b'), conditionCase('a')], mode: 'case' },
      [1, 0, 2],
    )
  })

  it('moves a case down', () => {
    const { onPortsChange } = renderCases([
      conditionCase('a'),
      conditionCase('b'),
    ])
    fireEvent.click(screen.getByRole('button', { name: 'Move case 1 down' }))
    expect(onPortsChange).toHaveBeenCalledWith(
      { cases: [conditionCase('b'), conditionCase('a')], mode: 'case' },
      [1, 0, 2],
    )
  })

  it('cannot move the first case up or the last case down', () => {
    renderCases([conditionCase('a'), conditionCase('b')])
    expect(
      screen.getByRole('button', { name: 'Move case 1 up' }),
    ).toBeDisabled()
    expect(
      screen.getByRole('button', { name: 'Move case 2 down' }),
    ).toBeDisabled()
  })

  it('keeps each case editing as it did after a move', () => {
    const { onChange } = renderCases([
      conditionCase(['abc']),
      conditionCase('b'),
    ])
    fireEvent.click(screen.getByRole('button', { name: 'Move case 1 down' }))
    fireEvent.change(screen.getByLabelText('Case 2 condition 1 value'), {
      target: { value: '[1]' },
    })
    expect(onChange).toHaveBeenLastCalledWith([
      conditionCase('b'),
      conditionCase([1]),
    ])
  })

  it('keeps each case editing as it did after a case is removed', () => {
    const { onChange } = renderCases([
      conditionCase(['abc']),
      conditionCase('b'),
    ])
    fireEvent.click(screen.getByRole('button', { name: 'Remove case 1' }))
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
    fireEvent.change(screen.getByLabelText('Case 1 condition 1 value'), {
      target: { value: '[1]' },
    })
    expect(onChange).toHaveBeenLastCalledWith([conditionCase('[1]')])
  })

  it('names the conditions of each case after the case', () => {
    renderCases([conditionCase('a'), conditionCase('b')])
    expect(
      screen.getByLabelText('Case 2 condition 1 value'),
    ).toBeInTheDocument()
  })

  it('keeps the label when a condition of the case changes', () => {
    const { onChange } = renderCases([conditionCase('a', 'Prod')])
    fireEvent.change(screen.getByLabelText('Case 1 condition 1 value'), {
      target: { value: 'z' },
    })
    expect(onChange).toHaveBeenLastCalledWith([conditionCase('z', 'Prod')])
  })

  it('keeps the label when the case matches any condition', () => {
    const { onChange } = renderCases([conditionCase('a', 'Prod')])
    fireEvent.click(screen.getByRole('radio', { name: 'Any' }))
    expect(onChange).toHaveBeenLastCalledWith([
      { ...conditionCase('a', 'Prod'), match: 'any' },
    ])
  })

  it('names a case by its position until it has a label', () => {
    const { onChange } = renderCases([conditionCase('a'), conditionCase('b')])
    const input = screen.getByLabelText('Case 2 label')
    expect(input).toHaveAttribute('placeholder', 'Case 2')
    fireEvent.change(input, { target: { value: 'Staging' } })
    expect(onChange).toHaveBeenLastCalledWith([
      conditionCase('a'),
      conditionCase('b', 'Staging'),
    ])
  })

  it('warns about cases with the same name', () => {
    renderCases([conditionCase('a', 'Case 2'), conditionCase('b')])
    expect(
      screen.getAllByText('Another case is also named Case 2.'),
    ).toHaveLength(2)
  })

  it('warns about a case named No match', () => {
    renderCases([conditionCase('a', 'No match')])
    expect(
      screen.getByText(
        'No match is the port when no case holds. Use another label.',
      ),
    ).toBeInTheDocument()
  })

  it('shows the No match port after the cases', () => {
    renderCases([conditionCase('a')])
    const lastCase = screen.getByLabelText('Case 1 label')
    expect(
      lastCase.compareDocumentPosition(screen.getByText('No match')) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
  })
})
