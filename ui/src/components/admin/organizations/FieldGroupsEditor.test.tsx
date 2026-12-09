import { useState } from 'react'

import { describe, expect, it } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import { type FieldGroup, FieldGroupsEditor } from './FieldGroupsEditor'

function Harness({ initial }: { initial: FieldGroup[] }) {
  const [value, setValue] = useState(initial)
  return (
    <>
      <FieldGroupsEditor onChange={setValue} value={value} />
      <output>{value.map((g) => g.slug).join(',')}</output>
    </>
  )
}

describe('FieldGroupsEditor', () => {
  it('keeps a new slug new when it passes through a saved slug', () => {
    render(<Harness initial={[{ label: 'Build', slug: 'build' }]} />)
    fireEvent.click(screen.getByRole('button', { name: /add group/i }))
    const input = screen.getByLabelText('Group 2 label')
    fireEvent.change(input, { target: { value: 'build' } })
    fireEvent.change(input, { target: { value: 'build tools' } })
    expect(screen.getByRole('status')).toHaveTextContent('build,build-tools')
  })

  it('keeps a saved slug on rename', () => {
    render(<Harness initial={[{ label: 'Build', slug: 'build' }]} />)
    fireEvent.change(screen.getByLabelText('Group 1 label'), {
      target: { value: 'Deploy' },
    })
    expect(screen.getByRole('status')).toHaveTextContent('build')
  })

  it('limits a generated slug to 63 characters', () => {
    render(<Harness initial={[]} />)
    fireEvent.click(screen.getByRole('button', { name: /add group/i }))
    fireEvent.change(screen.getByLabelText('Group 1 label'), {
      target: { value: 'a'.repeat(64) },
    })
    expect(screen.getByRole('status').textContent).toHaveLength(63)
  })
})
