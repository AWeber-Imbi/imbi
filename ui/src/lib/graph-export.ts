import type { GraphCanvasRef } from 'reagraph'

// Space around the content in the exported image, in CSS pixels.
const PADDING_PX = 48
// Overlap between frames, in CSS pixels; wider than the longest label.
const TILE_OVERLAP_PX = 200
// ponytail: browsers refuse canvases past ~16k px a side; larger graphs
// export scaled down. Raise only with a tiled/streamed PNG encoder.
const MAX_SIDE = 16384

export interface Bounds {
  maxX: number
  maxY: number
  minX: number
  minY: number
}

/**
 * Find the pixel box that holds everything that differs from the
 * background. The top-left pixel is taken as the background color.
 * Returns null when the image has no content.
 */
export function contentBounds(
  data: Uint8ClampedArray,
  width: number,
  height: number,
): Bounds | null {
  let minX = width
  let minY = height
  let maxX = -1
  let maxY = -1
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const i = (y * width + x) * 4
      let k = 0
      while (k < 4 && Math.abs(data[i + k] - data[k]) <= 8) k++
      if (k < 4) {
        if (x < minX) minX = x
        if (x > maxX) maxX = x
        if (y < minY) minY = y
        if (y > maxY) maxY = y
      }
    }
  }
  return maxX < 0 ? null : { maxX, maxY, minX, minY }
}

const nextFrame = () =>
  new Promise<void>((resolve) =>
    requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
  )

/**
 * Render the whole graph at the given 100% camera distance, cropped to
 * its content plus padding, and return it as a PNG blob. The WebGL
 * canvas must be created with preserveDrawingBuffer so it can be copied
 * after a frame is drawn. The camera is restored when done.
 */
export async function exportGraphPng(
  graph: GraphCanvasRef,
  glCanvas: HTMLCanvasElement,
  zoom100Distance: number,
  background: string,
): Promise<Blob | null> {
  const controls = graph.getControls()
  const camera = controls.camera
  const fov = (camera as unknown as { fov: number }).fov
  const savedPosition = camera.position.clone()
  const savedTarget = controls.getTarget(camera.position.clone())
  const viewW = glCanvas.clientWidth
  const viewH = glCanvas.clientHeight
  // World units per CSS pixel at a given camera distance (z = 0 plane).
  const unitsPerPx = (distance: number) =>
    (2 * distance * Math.tan((fov * Math.PI) / 360)) / viewH

  try {
    // fitNodesInView is typed void but returns a promise.
    await (graph.fitNodesInView(undefined, {
      animated: false,
    }) as unknown as Promise<void>)
    await nextFrame()

    // Find the content box in the fitted view, then map it to world units.
    const probe = document.createElement('canvas')
    probe.width = viewW
    probe.height = viewH
    const probeCtx = probe.getContext('2d', { willReadFrequently: true })!
    probeCtx.drawImage(glCanvas, 0, 0, viewW, viewH)
    const box = contentBounds(
      probeCtx.getImageData(0, 0, viewW, viewH).data,
      viewW,
      viewH,
    )
    if (!box) return null
    const fitTarget = controls.getTarget(camera.position.clone())
    const fitUnits = unitsPerPx(controls.distance)
    const units = unitsPerPx(zoom100Distance)
    const pad = PADDING_PX * units
    const left = fitTarget.x + (box.minX - viewW / 2) * fitUnits - pad
    const right = fitTarget.x + (box.maxX + 1 - viewW / 2) * fitUnits + pad
    const top = fitTarget.y - (box.minY - viewH / 2) * fitUnits + pad
    const bottom = fitTarget.y - (box.maxY + 1 - viewH / 2) * fitUnits - pad

    const fullW = (right - left) / units
    const fullH = (top - bottom) / units
    const scale = Math.min(1, MAX_SIDE / fullW, MAX_SIDE / fullH)
    const out = document.createElement('canvas')
    out.width = Math.ceil(fullW * scale)
    out.height = Math.ceil(fullH * scale)
    const ctx = out.getContext('2d')!
    ctx.fillStyle = background
    ctx.fillRect(0, 0, out.width, out.height)

    // Pan across the box and copy only the inner part of each frame. The
    // renderer skips a label whose node is outside the view, so a label that
    // crosses a frame edge is cut; the overlap keeps every copied label whole.
    const margin = Math.min(TILE_OVERLAP_PX, viewW / 4, viewH / 4)
    const innerW = viewW - 2 * margin
    const innerH = viewH - 2 * margin
    const dpr = glCanvas.width / viewW
    for (let j = 0; j * innerH * units < top - bottom; j++) {
      for (let i = 0; i * innerW * units < right - left; i++) {
        const cx = left + (i + 0.5) * innerW * units
        const cy = top - (j + 0.5) * innerH * units
        await controls.setLookAt(cx, cy, zoom100Distance, cx, cy, 0, false)
        await nextFrame()
        ctx.drawImage(
          glCanvas,
          margin * dpr,
          margin * dpr,
          innerW * dpr,
          innerH * dpr,
          i * innerW * scale,
          j * innerH * scale,
          innerW * scale,
          innerH * scale,
        )
      }
    }
    return await new Promise<Blob | null>((resolve) =>
      out.toBlob(resolve, 'image/png'),
    )
  } finally {
    await controls.setLookAt(
      savedPosition.x,
      savedPosition.y,
      savedPosition.z,
      savedTarget.x,
      savedTarget.y,
      savedTarget.z,
      false,
    )
  }
}
