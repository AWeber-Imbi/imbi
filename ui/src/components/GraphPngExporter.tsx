import { type RefObject, useEffect } from 'react'

import { useThree } from '@react-three/fiber'
import {
  Box3,
  type Mesh,
  type Object3D,
  OrthographicCamera,
  type PerspectiveCamera,
  Quaternion,
  type Scene,
  Vector2,
  type WebGLRenderer,
} from 'three'

// Space around the content in the exported image, in CSS pixels.
const PADDING_PX = 48
// Largest angle, in radians, that counts as the same rotation.
const EPSILON = 1e-4
const IDENTITY = new Quaternion()
// ponytail: browsers refuse canvases past ~16k px a side; larger graphs
// export scaled down. Raise only with a tiled/streamed PNG encoder.
const MAX_SIDE = 16384
// Size of each rendered tile, in pixels.
const TILE_PX = 4096

export type GraphPngExport = () => Promise<Blob | null>

interface GraphPngExporterProps {
  exportRef: RefObject<GraphPngExport | null>
  zoom100Distance: number
}

/**
 * Place inside `<GraphCanvas>`. Puts a function in `exportRef` that renders
 * the whole graph at 100% zoom, cropped to its content plus padding, as PNG.
 */
export function GraphPngExporter({
  exportRef,
  zoom100Distance,
}: GraphPngExporterProps) {
  const gl = useThree((s) => s.gl)
  const scene = useThree((s) => s.scene)
  const camera = useThree((s) => s.camera) as PerspectiveCamera
  useEffect(() => {
    exportRef.current = () => exportPng(gl, scene, camera, zoom100Distance)
    return () => {
      exportRef.current = null
    }
  }, [gl, scene, camera, zoom100Distance, exportRef])
  return null
}

/**
 * Bounds of what the render draws: visible meshes, without fully
 * transparent ones such as the hidden selection ring of each node.
 */
function contentBox(scene: Scene): Box3 {
  scene.updateMatrixWorld()
  const box = new Box3()
  const part = new Box3()
  scene.traverseVisible((o) => {
    const { geometry, material } = o as Mesh
    if (!geometry || !material) return
    const materials = Array.isArray(material) ? material : [material]
    if (materials.every((m) => m.opacity === 0)) return
    if (!geometry.boundingBox) geometry.computeBoundingBox()
    box.union(part.copy(geometry.boundingBox!).applyMatrix4(o.matrixWorld))
  })
  return box
}

function exportPng(
  gl: WebGLRenderer,
  scene: Scene,
  camera: PerspectiveCamera,
  zoom100Distance: number,
): Promise<Blob | null> {
  // Turn billboards to face the unrotated export camera before measuring;
  // they face the live camera, which the user can rotate.
  const turned = faceExportCamera(
    scene,
    camera.getWorldQuaternion(new Quaternion()),
  )
  try {
    return renderPng(gl, scene, camera, zoom100Distance)
  } finally {
    for (const [o, q] of turned) {
      o.quaternion.copy(q)
      o.updateMatrixWorld()
    }
  }
}

/**
 * drei billboards have the live camera's world rotation. Give each one the
 * identity world rotation that the export camera has. Returns the old local
 * rotations, to restore after the render.
 */
function faceExportCamera(
  root: Object3D,
  cameraQ: Quaternion,
  turned: [Object3D, Quaternion][] = [],
): [Object3D, Quaternion][] {
  // ponytail: finds billboards by a world rotation equal to the camera's;
  // other objects at that exact rotation would turn too.
  if (cameraQ.angleTo(IDENTITY) < EPSILON) return turned
  const q = new Quaternion()
  for (const child of root.children) {
    if (child.getWorldQuaternion(q).angleTo(cameraQ) < EPSILON) {
      turned.push([child, child.quaternion.clone()])
      child.quaternion.copy(root.getWorldQuaternion(q).invert())
      child.updateMatrixWorld()
    } else {
      faceExportCamera(child, cameraQ, turned)
    }
  }
  return turned
}

function renderPng(
  gl: WebGLRenderer,
  scene: Scene,
  camera: PerspectiveCamera,
  zoom100Distance: number,
): Promise<Blob | null> {
  const box = contentBox(scene)
  if (box.isEmpty()) return Promise.resolve(null)
  // World units per CSS pixel at 100% zoom, on the z = 0 plane.
  const units =
    (2 * zoom100Distance * Math.tan((camera.fov * Math.PI) / 360)) /
    gl.domElement.clientHeight
  const pad = PADDING_PX * units
  const worldW = box.max.x - box.min.x + 2 * pad
  const worldH = box.max.y - box.min.y + 2 * pad
  const scale = Math.min(1, (MAX_SIDE * units) / Math.max(worldW, worldH))
  const out = document.createElement('canvas')
  out.width = Math.ceil((worldW / units) * scale)
  out.height = Math.ceil((worldH / units) * scale)
  const ctx = out.getContext('2d')!

  // A separate camera frames the whole box; each tile renders one part of
  // its view. The live camera is not touched.
  const view = new OrthographicCamera(
    -worldW / 2,
    worldW / 2,
    worldH / 2,
    -worldH / 2,
    1,
    zoom100Distance * 2,
  )
  view.position.set(
    (box.min.x + box.max.x) / 2,
    (box.min.y + box.max.y) / 2,
    zoom100Distance,
  )
  view.updateMatrixWorld()

  // Render large tiles at 1x, then put the canvas back. Render and copy in
  // the same task so the drawing buffer is still intact.
  const tile = Math.min(
    TILE_PX,
    gl.capabilities.maxTextureSize,
    Math.max(out.width, out.height),
  )
  const size = gl.getSize(new Vector2())
  const pixelRatio = gl.getPixelRatio()
  gl.setPixelRatio(1)
  gl.setSize(tile, tile, false)
  try {
    for (let y = 0; y < out.height; y += tile) {
      for (let x = 0; x < out.width; x += tile) {
        view.setViewOffset(out.width, out.height, x, y, tile, tile)
        gl.render(scene, view)
        ctx.drawImage(gl.domElement, x, y)
      }
    }
  } finally {
    gl.setPixelRatio(pixelRatio)
    gl.setSize(size.x, size.y, false)
  }
  return new Promise((resolve) =>
    out.toBlob((blob) => {
      out.width = 0
      resolve(blob)
    }, 'image/png'),
  )
}
