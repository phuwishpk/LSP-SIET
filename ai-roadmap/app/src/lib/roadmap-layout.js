/**
 * Turn a roadmap's nodes into boxes and connector lines.
 *
 * Main nodes (no parent) run top to bottom and are grouped into lanes by
 * category. A node's children branch out recursively to the right across
 * arbitrary depth columns (main -> sub -> detail -> deeper levels). Pure function - no DOM.
 */

const MAIN = { x: 184, w: 272, h: 56 }
const SUB = { x: 536, w: 256, h: 48 }
const DETAIL = { x: 856, w: 300, h: 50 }
const DEEPER_STEP = 356
const GAP_MAIN = 30
const GAP_BRANCH = 12
const LANE_PAD = 24
const EDGE_PAD = 16

function columnFor(depth) {
  if (depth === 0) return { ...MAIN, kind: 'main' }
  if (depth === 1) return { ...SUB, kind: 'sub' }
  return { x: DETAIL.x + (depth - 2) * DEEPER_STEP, w: DETAIL.w, h: DETAIL.h, kind: 'detail' }
}

/**
 * The five learning stages get fixed colours; anything else cycles.
 * Text-safe shades of the SIET Pink accents (root DESIGN.md: blue, green,
 * orange, purple, pink, gold); the values live in app.css (--stage-1..6) so
 * the dark theme can lighten them.
 */
const STAGE_COLORS = {
  พื้นฐาน: 'var(--stage-1)',
  แนวคิดหลัก: 'var(--stage-2)',
  ฝึกปฏิบัติ: 'var(--stage-3)',
  ประยุกต์: 'var(--stage-4)',
  'ทบทวน/ประเมิน': 'var(--stage-5)',
}
const FALLBACK_COLORS = [1, 2, 3, 4, 5, 6].map((n) => `var(--stage-${n})`)

/**
 * Plans made before the Thai stage names used a software-project set
 * (planning, design, ...). They are shown in Thai, in the colour of the
 * matching learning stage.
 */
const LEGACY_STAGES = {
  planning: { label: 'วางแผน', stage: 'พื้นฐาน' },
  design: { label: 'ออกแบบ', stage: 'แนวคิดหลัก' },
  development: { label: 'ลงมือทำ', stage: 'ฝึกปฏิบัติ' },
  testing: { label: 'ทดสอบ', stage: 'ทบทวน/ประเมิน' },
  deployment: { label: 'นำไปใช้', stage: 'ประยุกต์' },
}

const legacyOf = (category) => LEGACY_STAGES[String(category || '').trim().toLowerCase()]

/** The stage name as shown to the learner. */
export function categoryLabel(category) {
  const text = String(category || '').trim()
  return legacyOf(text)?.label || text || 'ทั่วไป'
}

export function categoryColor(category, index = 0) {
  const key = (legacyOf(category)?.stage || String(category || '')).replace(/\s+/g, '')
  return STAGE_COLORS[key] || FALLBACK_COLORS[index % FALLBACK_COLORS.length]
}

const byOrder = (a, b) => (Number(a.order) || 0) - (Number(b.order) || 0)

function stackHeight(count, itemHeight) {
  return count ? count * itemHeight + (count - 1) * GAP_BRANCH : 0
}

/** One parent to its children: a stub, a trunk when there are several, arrows in. */
function branchLines(fromX, fromY, trunkX, children, toX) {
  if (!children.length) return []
  if (children.length === 1 && Math.abs(children[0].cy - fromY) < 1) {
    return [{ kind: 'dashed', arrow: true, points: [[fromX, fromY], [toX, fromY]] }]
  }
  const ys = children.map((c) => c.cy)
  const lines = [
    { kind: 'dashed', arrow: false, points: [[fromX, fromY], [trunkX, fromY]] },
    { kind: 'dashed', arrow: false, points: [[trunkX, Math.min(...ys, fromY)], [trunkX, Math.max(...ys, fromY)]] },
  ]
  for (const child of children) {
    lines.push({ kind: 'dashed', arrow: true, points: [[trunkX, child.cy], [toX, child.cy]] })
  }
  return lines
}

/** A lane ends LANE_PAD below its last block (`cursor` sits GAP_MAIN past it). */
function closeLane(lane, cursor) {
  lane.height = cursor - GAP_MAIN + LANE_PAD - lane.top
}

export function layoutRoadmap(rawNodes) {
  const nodes = (rawNodes || []).map((node, index) => ({ ...node, id: String(node.id), order: node.order ?? index }))
  const ids = new Set(nodes.map((node) => node.id))
  const childrenOf = new Map()
  const mains = []
  for (const node of nodes) {
    const parent = node.parent != null && ids.has(String(node.parent)) ? String(node.parent) : null
    if (parent === null) mains.push(node)
    else childrenOf.set(parent, [...(childrenOf.get(parent) || []), node])
  }
  mains.sort(byOrder)
  for (const list of childrenOf.values()) list.sort(byOrder)

  const boxes = []
  const lines = []
  const lanes = []
  let maxRight = MAIN.x + MAIN.w
  let cursor = LANE_PAD
  let lane = null
  let previousMain = null

  function measureSubtree(node, depth, seen) {
    const col = columnFor(depth)
    if (seen.has(node.id)) return { node, depth, col, children: [], height: col.h, childrenHeight: 0 }
    const nextSeen = new Set(seen)
    nextSeen.add(node.id)
    const rawChildren = childrenOf.get(node.id) || []
    const children = rawChildren.map((child) => measureSubtree(child, depth + 1, nextSeen))
    const childrenHeight = children.length
      ? children.reduce((sum, item) => sum + item.height, 0) + (children.length - 1) * GAP_BRANCH
      : 0
    return {
      node,
      depth,
      col,
      children,
      childrenHeight,
      height: Math.max(col.h, childrenHeight),
    }
  }

  function placeSubtree(tree, top, color, mainIndex) {
    const { node, depth, col, children, childrenHeight, height } = tree
    const y = top + (height - col.h) / 2
    const box = {
      id: node.id,
      kind: col.kind,
      node,
      ...(depth === 0 ? { index: mainIndex + 1 } : {}),
      color,
      x: col.x,
      y,
      w: col.w,
      h: col.h,
      cy: y + col.h / 2,
    }
    boxes.push(box)
    maxRight = Math.max(maxRight, col.x + col.w)

    if (children.length) {
      const childCol = columnFor(depth + 1)
      let childCursor = top + (height - childrenHeight) / 2
      const childBoxes = []
      for (const childTree of children) {
        const childBox = placeSubtree(childTree, childCursor, color, mainIndex)
        childBoxes.push(childBox)
        childCursor += childTree.height + GAP_BRANCH
      }
      lines.push(...branchLines(col.x + col.w, box.cy, (col.x + col.w + childCol.x) / 2, childBoxes, childCol.x))
    }
    return box
  }

  mains.forEach((main, mainIndex) => {
    const category = main.category || 'ทั่วไป'
    if (!lane || lane.category !== category) {
      if (lane) {
        closeLane(lane, cursor)
        cursor = lane.top + lane.height + LANE_PAD
      }
      lane = { category, label: categoryLabel(category), color: categoryColor(category, lanes.length), top: cursor - LANE_PAD, height: 0 }
      lanes.push(lane)
    }

    const tree = measureSubtree(main, 0, new Set())
    const mainBox = placeSubtree(tree, cursor, lane.color, mainIndex)
    if (previousMain) {
      lines.push({
        kind: 'solid', arrow: true,
        points: [[MAIN.x + MAIN.w / 2, previousMain.y + MAIN.h], [MAIN.x + MAIN.w / 2, mainBox.y]],
      })
    }
    previousMain = mainBox
    cursor += tree.height + GAP_MAIN
  })

  if (lane) closeLane(lane, cursor)
  const height = lane ? lane.top + lane.height : 0
  return { width: maxRight + EDGE_PAD, height, lanes, boxes, lines }
}
