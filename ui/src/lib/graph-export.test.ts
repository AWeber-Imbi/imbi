import { describe, expect, it } from 'vitest'

import { contentBounds } from './graph-export'

function image(width: number, height: number, dots: [number, number][]) {
  const data = new Uint8ClampedArray(width * height * 4).fill(255)
  for (const [x, y] of dots) data.set([0, 0, 0, 255], (y * width + x) * 4)
  return data
}

describe('contentBounds', () => {
  it('returns the box around non-background pixels', () => {
    expect(
      contentBounds(
        image(10, 8, [
          [2, 3],
          [7, 5],
        ]),
        10,
        8,
      ),
    ).toEqual({
      maxX: 7,
      maxY: 5,
      minX: 2,
      minY: 3,
    })
  })

  it('returns null for a blank image', () => {
    expect(contentBounds(image(4, 4, []), 4, 4)).toBeNull()
  })
})
