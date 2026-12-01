// Run from the repo root: node --test ai-roadmap/app/src/lib/*.test.mjs (pure functions, no bundler)
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { categoryColor, categoryLabel, layoutRoadmap } from './roadmap-layout.js'

test('old plans with English stage names read in Thai', () => {
  assert.equal(categoryLabel('planning'), 'วางแผน')
  assert.equal(categoryLabel('Design'), 'ออกแบบ')
  assert.equal(categoryLabel('development'), 'ลงมือทำ')
  assert.equal(categoryLabel('testing'), 'ทดสอบ')
  assert.equal(categoryLabel('deployment'), 'นำไปใช้')
  assert.equal(categoryLabel('พื้นฐาน'), 'พื้นฐาน')
  assert.equal(categoryLabel(''), 'ทั่วไป')
})

test('an English stage keeps the colour of its Thai twin', () => {
  assert.equal(categoryColor('planning'), categoryColor('พื้นฐาน'))
})

test('lanes carry the Thai label', () => {
  const layout = layoutRoadmap([
    { id: 1, label: 'a', category: 'planning' },
    { id: 2, label: 'b', category: 'design' },
  ])
  assert.deepEqual(layout.lanes.map((lane) => lane.label), ['วางแผน', 'ออกแบบ'])
})

test('3-level curriculum tree with custom categories places main, sub and detail columns', () => {
  const layout = layoutRoadmap([
    { id: 'n1', label: 'แผนการศึกษาปีที่ 1', category: 'แผนการศึกษาปีที่ 1', parent: null, order: 1 },
    { id: 'n2', label: 'ภาคการศึกษาที่ 1', category: 'แผนการศึกษาปีที่ 1', parent: 'n1', order: 1 },
    { id: 'n3', label: 'พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์', category: 'แผนการศึกษาปีที่ 1', parent: 'n2', order: 1 },
    { id: 'n4', label: 'ระบบคอมพิวเตอร์', category: 'แผนการศึกษาปีที่ 1', parent: 'n2', order: 2 },
  ])
  assert.deepEqual(layout.lanes.map((l) => l.label), ['แผนการศึกษาปีที่ 1'])
  const byId = Object.fromEntries(layout.boxes.map((b) => [b.id, b]))
  assert.equal(byId.n1.kind, 'main')
  assert.equal(byId.n2.kind, 'sub')
  assert.equal(byId.n3.kind, 'detail')
  assert.equal(byId.n4.kind, 'detail')
  assert.ok(byId.n1.x < byId.n2.x && byId.n2.x < byId.n3.x)
  assert.ok(byId.n3.y < byId.n4.y)
})

test('recursive layout supports 5 levels below main (6 columns) without overlap', () => {
  const layout = layoutRoadmap([
    { id: 'n0', label: 'รายวิชาเลือก', category: 'วิชาเลือก', parent: null, order: 1 },
    { id: 'n1', label: 'ระบบฝังตัวเรียลไทม์', parent: 'n0', order: 1 },
    { id: 'n2', label: 'ระบบปฏิบัติการเรียลไทม์', parent: 'n1', order: 1 },
    { id: 'n3', label: 'Task Scheduling', parent: 'n2', order: 1 },
    { id: 'n4', label: 'Preemptive Priority', parent: 'n3', order: 1 },
    { id: 'n5', label: 'Priority Inversion & Inheritance', parent: 'n4', order: 1 },
  ])
  const byId = Object.fromEntries(layout.boxes.map((b) => [b.id, b]))
  assert.equal(layout.boxes.length, 6)
  for (let i = 0; i < 5; i += 1) {
    assert.ok(byId[`n${i}`].x + byId[`n${i}`].w < byId[`n${i + 1}`].x)
  }
  assert.ok(layout.width > byId.n5.x + byId.n5.w)
})
