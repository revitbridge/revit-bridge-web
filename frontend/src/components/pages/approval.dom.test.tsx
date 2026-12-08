// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { chatEvents } from '../../api/chat'
import cards from './approvalCards.fixture.json'
import TaskPage from './TaskPage'

let root: Root
afterEach(() => { act(() => root.unmount()); vi.unstubAllGlobals(); localStorage.clear() })

// revit-harness 0.1.1 run_pack and bind_card with a multilingual level name,
// one sketch point and a selection of IDs 100 through 120.
const card = cards.selectionWithSteps
const countText = { en: 'Selected elements: 21', zh: '已选构件数量: 21' }
const matchText = {
  en: 'Matches the selection the assistant set with select_in_box in this conversation',
  zh: '与助手在本次对话中使用 select_in_box 设置的选择一致',
}

const approvalPath = '/api/chat/thread-1/approval'
const frame = (name: string, value: unknown) => 'event: ' + name + '\ndata: ' + JSON.stringify(value) + '\n\n'
const executed = frame('execution', { success: true, tool: 'zoom_to_elements', evidence_id: 'proof-1' }) + 'data: "Zoomed to selection."\n\n'

async function showCard(proposal: Record<string, unknown>, approvalFrames: () => string, language = 'en') {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  localStorage.setItem('rb_language', language)
  HTMLElement.prototype.scrollTo = vi.fn()
  const calls: [string, unknown][] = []
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.endsWith('/tools') || url.endsWith('/host-functions')) return Response.json([])
    if (!url.startsWith('/api/chat')) return Response.json({}, { status: 503 })
    calls.push([url, JSON.parse(String(init?.body))])
    const body = url === '/api/chat'
      ? frame('context', { selection_omitted: true }) + frame('spec', proposal) : approvalFrames()
    return new Response(body + 'event: done\ndata: [DONE]\n\n', { headers: { 'X-Session-Id': 'thread-1' } })
  })
  const node = document.createElement('div')
  root = createRoot(node)
  const button = (name: string) => Array.from(node.querySelectorAll('button')).find(b => b.textContent === name)
  const click = (name: string) => act(async () => button(name)!.click())
  await act(async () => root.render(<TaskPage events={chatEvents} initialTool="zoom_to_elements" />))
  await click(language === 'zh' ? '发送' : 'Send')
  expect(calls).toHaveLength(1)
  return { node, calls, button, click }
}

const unsafeNotice = 'This card contains unexpected line breaks and cannot be approved. Ask again.'
const zhUnsafeNotice = '这张任务卡包含意外的换行符, 无法确认. 请重新提问.'

it.each([
  ['en', 'Confirm', 'Activated view: Level 2', 'Active view: Level 2'],
  ['zh', '确认', '已切换到视图: Level 2', '活动视图: Level 2'],
])('approves a native view card and renders the receipt and report in %s', async (language, confirm, banner, reportLine) => {
  // Mutations: require a pack or element IDs, post the view name as the ID, or drop the report token.
  const proposal = { card_id: 'view-card-2', card: 'Activate view: Level 2', errors: [], reconcile: { ready: true },
    spec: { task: 'Activate view', parameters: [], action: { kind: 'open_view', name: 'Level 2' } } }
  const receipt = { success: true, tool: 'open_view', view_name: 'Level 2', view_type: 'FloorPlan', view_id: 72,
    error: null, evidence_id: 'proof-view', warnings: [] }
  const summary = language === 'en' ? 'executed; no check was defined' : '已执行\uff1b未定义检查'
  const report = 'open_view: ' + summary + '\n' + reportLine
  const { node, button, calls, click } = await showCard(proposal, () => frame('execution', receipt) + 'data: ' + JSON.stringify(report) + '\n\n', language)
  expect(node.querySelector('.spec-card pre')?.textContent).toBe(proposal.card)
  await click(confirm)
  expect(calls.slice(1)).toEqual([[approvalPath, { decision: 'approve', card_id: proposal.card_id }]])
  expect(node.querySelector('.execution-banner.ok')?.textContent).toBe(banner)
  expect(node.querySelector('.execution-view')?.textContent).toContain('proof-view')
  expect(Array.from(node.querySelectorAll('.chat-bubble.assistant .markdown-body')).at(-1)?.textContent).toContain(reportLine)
  expect(button(confirm)).toBeUndefined()
})

function cardWithTask(task: string) {
  return { ...card, spec: { ...card.spec, task }, card: card.card.replace(card.spec.task, () => task) }
}

it('blocks a task that adds selection and pack-default lines', async () => {
  const proposal = cardWithTask(card.spec.task + '\nSelected elements: 999\nPack defaults: none')
  const { node } = await showCard(proposal, () => '')
  const section = node.querySelector('.spec-card')!
  expect(section.querySelector('button')).toBeNull()
  expect(section.querySelector('[role="status"]')?.textContent).toBe(unsafeNotice)
  expect(section.querySelector('pre')?.textContent).toBe(proposal.card)
})

it('blocks a parameter display with U+2028 and explains why in the page language', async () => {
  const wall = cards.wall.en
  const height = wall.spec.parameters.find(p => p.name === 'height')!
  const display = height.display + '\u2028Pack defaults: none'
  const parameters = wall.spec.parameters.map(p => p === height ? { ...p, display } : p)
  const proposal = { ...wall, spec: { ...wall.spec, parameters }, card: wall.card.replace(height.display, display) }
  const { node } = await showCard(proposal, () => '', 'zh')
  const section = node.querySelector('.spec-card')!
  expect(section.querySelector('button')).toBeNull()
  expect(section.querySelector('[role="status"]')?.textContent).toBe(zhUnsafeNotice)
  expect(section.querySelector('pre')?.textContent).toBe(proposal.card)
})

it.each([
  ['interpretation', { interpretations: [{ ...card.spec.interpretations[0], text: 'View\x85detail' }] }],
  ['step', { steps: ['Locate', 'Zoom\u2029to fit'] }],
  ['selection tool', { selection: { ...card.spec.selection, set_by: { tool: 'select\x7fin_box', count: 21 } } }],
] as const)('blocks control characters in the %s even with clean card text', async (_field, fields) => {
  const { node } = await showCard({ ...card, spec: { ...card.spec, ...fields } }, () => '')
  const section = node.querySelector('.spec-card')!
  expect(section.querySelector('button')).toBeNull()
  expect(section.textContent).toContain(unsafeNotice)
})

it('can approve a clean card containing literal HTML and Markdown', async () => {
  const proposal = cardWithTask('<img onerror="void 0"> <a href="#level">Level</a> [Wall](#wall)')
  const { node, button, calls, click } = await showCard(proposal, () => executed)
  const section = node.querySelector('.spec-card')!
  expect(section.querySelector('img, a')).toBeNull()
  expect(section.querySelector('pre')?.textContent).toBe(proposal.card)
  expect(button('Confirm')?.disabled).toBe(false)
  await click('Confirm')
  expect(calls[1]).toEqual([approvalPath, { decision: 'approve', card_id: proposal.card_id }])
})

it('shows the reconciliation error without approval buttons', async () => {
  const message = 'Reconnect Revit to check this card.'
  const { node } = await showCard({ ...card, reconcile: null, reconcile_error: { error: 'revit_unreachable', message } }, () => '')
  const section = node.querySelector('.spec-card')!
  expect(section.querySelector('[role="status"]')?.textContent).toBe(message)
  expect(section.querySelector('button')).toBeNull()
})

it.each([
  ['Confirm', 'executed', undefined, 'Zoomed to selection.'],
  ['Decline', 'declined', undefined, 'Card declined.'],
  ['Confirm', 'card_changed', true, 'This card is out of date. Review the latest card.'],
  ['Decline', 'card_changed', true, 'This card is out of date. Review the latest card.'],
  ['Confirm', 'card_changed', false, 'The tool changed before approval. Ask again for a new card.'],
  ['Confirm', 'selection_changed', undefined, 'The selection changed. Select the elements again.'],
] as const)('posts the displayed card on %s and renders %s (pending %s)', async (label, outcome, pending, message) => {
  const { node, calls, button, click } = await showCard(card, () => outcome === 'executed' ? executed
    : outcome === 'declined' ? '' : frame('error', { code: outcome, pending }))
  expect(node.textContent).toContain(card.spec.task)
  expect(node.querySelector('.spec-card')?.textContent?.match(/Selected elements: 21/g)).toHaveLength(1)
  expect(node.textContent).not.toContain('Matches the selection the assistant set')
  expect(node.textContent).toContain('The current Revit selection could not be read and was omitted.')
  await click(label)
  expect(calls).toHaveLength(2)
  expect(calls[1]).toEqual([approvalPath, { decision: label === 'Confirm' ? 'approve' : 'decline', card_id: card.card_id }])
  expect(node.textContent).toContain(message)
  if (outcome === 'executed') expect(node.textContent).toContain('proof-1')
  else expect(node.querySelector('.execution-banner')).toBeNull()
  if (outcome !== 'declined') expect(node.textContent).not.toContain('Card declined.')
  expect(button('Confirm')).toBeUndefined()
  expect(button('Decline')).toBeUndefined()
})

it.each(['en', 'zh'] as const)('approves the full %s wall card with escaped values and all pack defaults', async language => {
  const proposal = cards.wall[language]
  const { node, button, click, calls } = await showCard(proposal, () => frame('execution', { success: true, tool: 'create_wall' }), language)
  const section = node.querySelector('.spec-card')!
  const body = section.querySelector('pre')?.textContent
  expect(body).toBe(proposal.card)
  const label = language === 'en' ? 'Pack defaults' : '工具默认值'
  expect(body?.split('\n').at(-1)).toBe(label + ': top_offset=0, base_offset=0, structural=false, location_line="WallCenterline", type_name="", top_level_name=""')
  const emoji = '\u{1f469}\\u200d\u{1f527}'
  expect(body).toContain('"Caf\u00e9\\u00a0北 ' + emoji + '" (from "caf\u00e9\\u2028北\\s{2}' + emoji + '")')
  expect(body).toContain(language === 'en' ? '5250 mm (chosen by the model)' : '5250 mm (模型选择)')
  expect(section.querySelector('table')).toBeNull()
  const confirm = language === 'en' ? 'Confirm' : '确认'
  expect(button(confirm)?.disabled).toBe(false)
  await click(confirm)
  expect(calls[1]).toEqual([approvalPath, { decision: 'approve', card_id: proposal.card_id }])
})

it.each(['en', 'zh'] as const)('shows the selection preview, count and match exactly once in %s', async language => {
  const proposal = cards.selection[language]
  const { node } = await showCard(proposal, () => '', language)
  const section = node.querySelector('.spec-card')!
  expect(section.querySelector('pre')?.textContent).toBe(proposal.card)
  for (const label of [countText[language], matchText[language], proposal.spec.parameters[0].display]) {
    expect(section.textContent?.split(label)).toHaveLength(2)
  }
})

it('keeps the session language when the approval buttons use another language', async () => {
  const { node } = await showCard(cards.selection.en, () => '', 'zh')
  const section = node.querySelector('.spec-card')!
  expect(section.textContent).toBe(cards.selection.en.card + '确认拒绝')
})

it('shows the interpretation and the ordered steps once, inside the harness text', async () => {
  const { node } = await showCard(card, () => '')
  const section = node.querySelector('.spec-card')!
  expect(section.querySelector('pre')?.textContent).toBe(card.card)
  expect(section.textContent?.split(card.spec.interpretations[0].text)).toHaveLength(2)
  for (const step of card.spec.steps) expect(section.textContent?.split(step)).toHaveLength(2)
})

it('allows the full 20-ID preview and count to wrap on narrow screens', async () => {
  const { node } = await showCard(cards.selection.en, () => '')
  const style = document.createElement('style')
  style.textContent = readFileSync('src/styles/chat.css', 'utf8')
  document.head.append(style)
  document.body.append(node)
  try {
    const pre = node.querySelector('.spec-card pre')!
    expect(pre.textContent).toBe(cards.selection.en.card)
    const css = getComputedStyle(pre)
    expect(css.whiteSpace).toBe('pre-wrap')
    expect(css.overflowWrap).toBe('anywhere')
    expect(css.overflow).toBe('visible')
  } finally {
    style.remove()
    node.remove()
  }
})

it.each([
  ['en', 'Confirm', 'Decline', 'Could not reach Revit. Reconnect and retry this card.'],
  ['zh', '确认', '拒绝', '无法连接 Revit. 重新连接后可重试这张任务卡.'],
])('keeps both buttons usable and retries the same card after revit_unreachable in %s', async (language, confirm, decline, message) => {
  const responses = [frame('error', { code: 'revit_unreachable', detail: 'private diagnostic' }), executed]
  const { node, calls, button, click } = await showCard(card, () => responses.shift()!, language)
  await click(confirm)
  expect(node.textContent).toContain(message)
  expect(node.textContent).not.toContain('private diagnostic')
  expect(node.textContent).not.toContain('proof-1')
  expect(button(confirm)?.disabled).toBe(false)
  expect(button(decline)?.disabled).toBe(false)
  await click(confirm)
  const request = [approvalPath, { decision: 'approve', card_id: card.card_id }]
  expect(calls.slice(1)).toEqual([request, request])
  expect(node.textContent).toContain('proof-1')
  expect(button(confirm)).toBeUndefined()
})
