import type { KeyboardEvent } from 'react'

const STEP: Record<string, number> = {
  ArrowDown: 1,
  ArrowLeft: -1,
  ArrowRight: 1,
  ArrowUp: -1,
}

/**
 * The arrow keys of a `role="radiogroup"`: move to the previous or next
 * `role="radio"` (wrapping) and select it, as a native radio group does.
 */
export function radioGroupKeyDown(e: KeyboardEvent<HTMLElement>) {
  const step = STEP[e.key]
  if (!step) return
  const radios = [
    ...e.currentTarget.querySelectorAll<HTMLElement>('[role="radio"]'),
  ]
  const i = radios.indexOf(document.activeElement as HTMLElement)
  if (i < 0) return
  e.preventDefault()
  const next = radios[(i + step + radios.length) % radios.length]
  next.focus()
  next.click()
}
