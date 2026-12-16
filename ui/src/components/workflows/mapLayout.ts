import { type Branch, type Flow, type Item, stepsOf } from './outline'
import type { WorkflowNode } from './types'

// Places the outline on a grid. A step goes below the step before it;
// its longest branch continues down and the others go to the right, so
// no box covers another and no line crosses a box.

export const BOX_W = 260
export const BOX_H = 76
export const ENTRY_H = 80
const GAP_X = 120
const GAP_Y = 48
const PAD = 30
const ENTRY_Y = 52
const PANEL_Y = 184
const TITLE_H = 44

export interface MapBox {
  branch?: Branch
  /** Stays with the step or the connection when the box moves. */
  key: string
  kind: 'entry' | 'group' | 'link' | 'step'
  node: WorkflowNode
  x: number
  y: number
}

interface MapEdge {
  d: string
  key: string
  label: string
  labelX: number
  labelY: number
  /** `side`: the label is centred on `labelX`. */
  side: boolean
}

interface MapLayout {
  boxes: MapBox[]
  edges: MapEdge[]
  height: number
  panelHeight: number
  panels: { key: string; title: string; width: number; x: number }[]
  panelY: number
  width: number
}

/** The branches of the flows with more than one step. */
export function longBranches(flows: Flow[]): string[] {
  const keys = (items: Item[]): string[] =>
    items.flatMap((item) => {
      if (item.kind === 'link') return []
      const main = mainBranch(item.branches)
      return item.branches.flatMap((b) => [
        ...(b !== main && stepsOf(b.items).length > 1 ? [b.key] : []),
        ...keys(b.items),
      ])
    })
  return flows.flatMap((flow) => keys(flow.items))
}

export function mapLayout(
  flows: Flow[],
  collapsed: ReadonlySet<string>,
): MapLayout {
  const boxes: MapBox[] = []
  const edges: MapEdge[] = []
  const panels: MapLayout['panels'] = []
  let x0 = PAD
  let rows = 1

  for (const flow of flows) {
    let cols = Math.max(1, flow.triggers.length)
    const left = x0
    const colX = (col: number) => left + PAD + col * (BOX_W + GAP_X)
    const rowY = (row: number) => PANEL_Y + TITLE_H + row * (BOX_H + GAP_Y)

    const add = (
      col: number,
      row: number,
      box: Omit<MapBox, 'x' | 'y'>,
    ): MapBox => {
      cols = Math.max(cols, col + 1)
      rows = Math.max(rows, row + 1)
      const placed = {
        ...box,
        x: colX(col),
        y: rowY(row),
      }
      boxes.push(placed)
      return placed
    }

    const down = (from: MapBox, to: MapBox, label = '') => {
      const x = from.x + BOX_W / 2
      edges.push({
        d: `M${x} ${from.y + BOX_H} V${to.y - 2}`,
        key: `${from.key}>${to.key}`,
        label,
        labelX: x + 12,
        labelY: to.y - GAP_Y / 2,
        side: false,
      })
    }

    const right = (from: MapBox, to: MapBox, label: string) => {
      const y = from.y + BOX_H / 2
      const end = to.y + BOX_H / 2
      // A lower box turns next to the step, left of the label.
      const turn = from.x + BOX_W + 14
      edges.push({
        d:
          end === y
            ? `M${from.x + BOX_W} ${y} H${to.x - 2}`
            : `M${from.x + BOX_W} ${y} H${turn} V${end} H${to.x - 2}`,
        key: `${from.key}>${to.key}`,
        label,
        labelX: (turn + to.x) / 2,
        labelY: end - 14,
        side: true,
      })
    }

    const placeBranch = (branch: Branch, col: number, row: number) =>
      collapsed.has(branch.key) && stepsOf(branch.items).length > 0
        ? {
            bottom: row + 1,
            first: add(col, row, {
              branch,
              key: `group/${branch.key}`,
              kind: 'group',
              node: branch.items[0].node,
            }),
          }
        : place(branch.items, col, row, branch.key)

    const place = (
      items: Item[],
      col: number,
      start: number,
      /** Names what leads to the first item. */
      from: string,
    ): { bottom: number; first: MapBox | undefined } => {
      let row = start
      let first: MapBox | undefined
      let before: MapBox | undefined
      for (const item of items) {
        const { kind, node } = item
        // A step has one box; a link has one for each way to its step.
        const key = kind === 'step' ? node.id : `link/${before?.key ?? from}`
        const box = add(col, row, { key, kind, node })
        first ??= box
        if (before && !(item.kind === 'step' && item.starts)) {
          down(before, box)
        }
        before = box
        row += 1
        if (item.kind === 'link' || item.branches.length === 0) continue
        const main = mainBranch(item.branches)
        let side = row - 1
        for (const branch of item.branches) {
          if (branch === main) continue
          const placed = placeBranch(branch, col + 1, side)
          if (placed.first) right(box, placed.first, branch.label)
          side = placed.bottom
        }
        row = Math.max(row, side)
        if (main) {
          const placed = placeBranch(main, col, row)
          if (placed.first) down(box, placed.first, main.label)
          row = placed.bottom
        }
        before = undefined
      }
      return { bottom: row, first }
    }

    const { first } = place(flow.items, 0, 0, flow.id)
    flow.triggers.forEach((node, i) => {
      boxes.push({
        key: `${flow.id}/entry/${node.id}`,
        kind: 'entry',
        node,
        x: colX(i),
        y: ENTRY_Y,
      })
      if (!first) return
      const x = colX(i) + BOX_W / 2
      const bus = ENTRY_Y + ENTRY_H + 32
      const end = first.x + BOX_W / 2
      edges.push({
        d: `M${x} ${ENTRY_Y + ENTRY_H} V${bus} H${end} V${first.y - 2}`,
        key: `${flow.id}/entry/${node.id}`,
        label: '',
        labelX: 0,
        labelY: 0,
        side: false,
      })
    })

    const width = PAD * 2 + cols * BOX_W + (cols - 1) * GAP_X
    panels.push({ key: flow.id, title: flow.title, width, x: left })
    x0 += width + 15
  }

  const panelHeight = TITLE_H + rows * (BOX_H + GAP_Y) - GAP_Y + PAD
  return {
    boxes,
    edges,
    height: PANEL_Y + panelHeight + 80,
    panelHeight,
    panels,
    panelY: PANEL_Y,
    width: x0 + PAD,
  }
}

/** The branch that continues down: the longest one. A last step of a
 * port that is not the first, such as `Stage refused`, goes right. */
function mainBranch(branches: Branch[]): Branch | undefined {
  let main: Branch | undefined
  let most = 0
  for (const branch of branches) {
    const size = Math.max(1, stepsOf(branch.items).length)
    if (size > most) [main, most] = [branch, size]
  }
  return most === 1 && main?.port !== 0 ? undefined : main
}
