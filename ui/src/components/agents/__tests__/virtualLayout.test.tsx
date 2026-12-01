import { afterEach, describe, expect, it, vi } from 'vitest'

import { renderHook } from '@/test/utils'

import { useVirtualRows } from '../virtualRows'
import { fireScroll } from './virtualLayout'

function mount() {
  const el = document.createElement('div')
  el.scrollTo = vi.fn()
  const { result } = renderHook(() =>
    useVirtualRows({
      count: 10,
      estimateSize: () => 100,
      getItemKey: (i) => i,
      scroller: { current: el },
    }),
  )
  return { el, virtualizer: result.current }
}

describe('fireScroll', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('ends the scroll at once and leaves no timer behind (#1102)', () => {
    const { el, virtualizer } = mount()
    fireScroll(el)
    expect(virtualizer.isScrolling).toBe(false)
    expect(vi.isFakeTimers()).toBe(false)
  })

  it('leaves the timers of a test that fakes them alone', () => {
    vi.useFakeTimers()
    const own = vi.fn()
    setTimeout(own, 1000)
    const { el, virtualizer } = mount()
    fireScroll(el)
    expect(vi.isFakeTimers()).toBe(true)
    expect(own).not.toHaveBeenCalled()
    expect(virtualizer.isScrolling).toBe(true)
    vi.advanceTimersByTime(1000)
    expect(own).toHaveBeenCalled()
    expect(virtualizer.isScrolling).toBe(false)
  })
})
