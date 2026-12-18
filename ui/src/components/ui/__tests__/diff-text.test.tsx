import { screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { render } from '@/test/utils'

import { DiffText } from '../diff-text'

describe('DiffText', () => {
  it('colors hunk lines that start with --- or +++', () => {
    render(
      <DiffText text={'--- a/x.md\n+++ b/x.md\n@@ -1 +1 @@\n----\n++++'} />,
    )
    expect(screen.getByText('--- a/x.md')).not.toHaveClass('text-danger')
    expect(screen.getByText('+++ b/x.md')).not.toHaveClass('text-success')
    expect(screen.getByText('----')).toHaveClass('text-danger')
    expect(screen.getByText('++++')).toHaveClass('text-success')
  })
})
