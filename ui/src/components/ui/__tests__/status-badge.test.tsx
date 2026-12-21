import { afterEach, describe, expect, it } from 'vitest'

import css from '@/index.css?raw'
import { render, screen } from '@/test/utils'

import { StatusBadge } from '../status-badge'

// The two status-icon rules of index.css, without the rest of the file.
const RULES = css.slice(
  css.indexOf('.status-icon {'),
  css.indexOf('}', css.indexOf('[data-color-vision]:not(')) + 1,
)

function iconDisplay(vision: null | string) {
  const root = document.documentElement
  if (vision) root.setAttribute('data-color-vision', vision)
  const { container } = render(
    <>
      <style>{RULES}</style>
      <StatusBadge status="success">Healthy</StatusBadge>
    </>,
  )
  const icon = container.querySelector('.status-icon')
  if (!icon) throw new Error('no status icon')
  return getComputedStyle(icon).display
}

describe('StatusBadge', () => {
  afterEach(() => document.documentElement.removeAttribute('data-color-vision'))

  it('renders the label and a status icon', () => {
    const { container } = render(
      <StatusBadge status="danger">Failed</StatusBadge>,
    )
    expect(screen.getByText('Failed')).toHaveClass('bg-danger')
    expect(container.querySelector('svg.status-icon')).toBeInTheDocument()
  })

  it('maps a kind to its badge color', () => {
    render(<StatusBadge status="running">Running</StatusBadge>)
    expect(screen.getByText('Running')).toHaveClass('bg-info')
  })

  it('keeps a variant that differs from the status color', () => {
    const { container } = render(
      <StatusBadge status="success" variant="default">
        Connected
      </StatusBadge>,
    )
    expect(screen.getByText('Connected')).toHaveClass('bg-action')
    expect(container.querySelector('svg.status-icon')).toBeInTheDocument()
  })

  it('has an icon for a neutral status', () => {
    const { container } = render(
      <StatusBadge status="neutral">Paused</StatusBadge>,
    )
    expect(container.querySelector('svg.status-icon')).toBeInTheDocument()
  })

  it('hides the icon with no color vision mode', () => {
    expect(iconDisplay(null)).toBe('none')
  })

  it('hides the icon in the default mode', () => {
    expect(iconDisplay('default')).toBe('none')
  })

  it.each(['red_green', 'blue_yellow'])('shows the icon in %s', (vision) => {
    expect(iconDisplay(vision)).toBe('inline-block')
  })
})
