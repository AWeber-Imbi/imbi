import { type RefObject, useLayoutEffect, useState } from 'react'

/**
 * Whether a one-line text fits beside a fixed element in a container.
 * `measure` holds the text on one line (white-space: nowrap); it fits
 * when its width is not more than the container width minus the width
 * of `beside`. Measured before paint, and again when any of the three
 * changes size.
 */
export function useFitsBeside(
  container: RefObject<HTMLElement | null>,
  beside: RefObject<HTMLElement | null>,
  measure: RefObject<HTMLElement | null>,
): boolean {
  const [fits, setFits] = useState(true)
  useLayoutEffect(() => {
    const elements = [container.current, beside.current, measure.current]
    const [box, fixed, text] = elements
    if (!box || !fixed || !text) return
    const check = () =>
      setFits(text.scrollWidth <= box.clientWidth - fixed.offsetWidth)
    check()
    const observer = new ResizeObserver(check)
    for (const el of elements) if (el) observer.observe(el)
    return () => observer.disconnect()
  }, [container, beside, measure])
  return fits
}
