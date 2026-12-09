import { useRef } from 'react'

import { act, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useFitsBeside } from '../useFitsBeside'

// jsdom has no layout: each element reports the width in its data-w.
const width = function (this: HTMLElement) {
  return Number(this.dataset.w ?? 0)
}

function Harness({
  box,
  name,
  text,
}: {
  box: number
  name: number
  text: number
}) {
  const container = useRef<HTMLDivElement>(null)
  const beside = useRef<HTMLDivElement>(null)
  const measure = useRef<HTMLSpanElement>(null)
  const fits = useFitsBeside(container, beside, measure)
  return (
    <div data-w={box} ref={container}>
      <div data-w={name} ref={beside} />
      <span data-w={text} ref={measure} />
      <p>{fits ? 'beside' : 'below'}</p>
    </div>
  )
}

let observed: (() => void) | undefined

describe('useFitsBeside', () => {
  beforeEach(() => {
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(
      width,
    )
    vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(
      width,
    )
    vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(
      width,
    )
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(callback: () => void) {
          observed = callback
        }
        disconnect() {}
        observe() {}
      },
    )
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('keeps a short text beside the name', () => {
    render(<Harness box={1000} name={200} text={500} />)
    expect(screen.getByText('beside')).toBeInTheDocument()
  })

  it('moves a long text below the name', () => {
    render(<Harness box={1000} name={200} text={900} />)
    expect(screen.getByText('below')).toBeInTheDocument()
  })

  it('checks again when the container resizes', () => {
    const { container } = render(<Harness box={1000} name={200} text={700} />)
    expect(screen.getByText('beside')).toBeInTheDocument()
    ;(container.firstChild as HTMLElement).dataset.w = '800'
    act(() => observed?.())
    expect(screen.getByText('below')).toBeInTheDocument()
  })
})
