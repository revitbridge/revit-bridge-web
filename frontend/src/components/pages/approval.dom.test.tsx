// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { chatEvents } from '../../api/chat'
import TaskPage from './TaskPage'

let root: Root
afterEach(() => { act(() => root.unmount()); vi.unstubAllGlobals(); localStorage.clear() })

const ids = Array.from({ length: 21 }, (_, i) => i + 100)
const setBy = { tool: 'select_in_box', count: 21 }
const selection = { document_id: 'doc', element_ids: ids }
const countText = { en: 'Selected elements: 21', zh: '已选构件数量: 21' }
const matchText = {
  en: 'Matches the selection the assistant set with select_in_box in this conversation',
  zh: '与助手在本次对话中使用 select_in_box 设置的选择一致',
}

// These are the card bodies emitted by revit-harness 0.1.0 for this selection.
function zoomCard(language: 'en' | 'zh', matched: boolean) {
  const display = ids.slice(0, 20).join(', ') + (language === 'en'
    ? ' (+1 more; 21 from the current selection)' : ' (另有 1 个; 当前共选择 21 个)')
  const spec = { task: 'Zoom to selection', action: { kind: 'run_tool', tool: 'zoom_to_elements' }, language,
    parameters: [{ name: 'element_ids', value: ids.join(','), display, source: 'tool', evidence: 'tool:current_selection' }],
    selection: matched ? { ...selection, set_by: setBy } : selection }
  const lines = ['Task: Zoom to selection', 'Tool: zoom_to_elements (run_tool)', 'Parameters:',
    '  element_ids = ' + display + ' source: tool (tool:current_selection)', countText[language]]
  if (matched) lines.push(matchText[language])
  return { card_id: 'displayed-zoom', selection_count: 21, spec, reconcile: { ready: true }, errors: [], card: lines.join('\n') }
}

const card = zoomCard('en', false)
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

it.each([
  ['Confirm', 'executed', 'Zoomed to selection.'],
  ['Decline', 'declined', 'Card declined.'],
  ['Confirm', 'card_changed', 'This card is out of date. Review the latest card.'],
  ['Decline', 'card_changed', 'This card is out of date. Review the latest card.'],
  ['Confirm', 'selection_changed', 'The selection changed. Select the elements again.'],
])('posts the displayed card on %s and renders %s', async (label, outcome, message) => {
  const { node, calls, button, click } = await showCard(card, () => outcome === 'executed' ? executed
    : outcome === 'declined' ? '' : frame('error', { code: outcome }))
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

it.each(['en', 'zh'] as const)('shows one localized match, count and parameter row for the %s harness card', async language => {
  const proposal = zoomCard(language, true)
  const { node } = await showCard(proposal, () => '', language)
  const section = node.querySelector('.spec-card')!
  const display = proposal.spec.parameters[0].display
  expect(section.textContent?.split(countText[language])).toHaveLength(2)
  expect(section.textContent?.split(setBy.tool)).toHaveLength(2)
  expect(Array.from(section.querySelectorAll('p')).find(p => p.textContent === countText[language])
    ?.nextElementSibling?.textContent).toBe(matchText[language])
  expect(section.querySelector('tbody tr td:nth-child(2)')?.textContent).toBe(display)
  expect(section.textContent?.split(display)).toHaveLength(2)
  expect(section.textContent).not.toContain(ids.join(','))
})

it('uses structured selection fields when the card wording or UI language changes', async () => {
  const proposal = { ...zoomCard('en', true), selection_count: 0,
    card: 'Selection size: 21\nSame selection as the assistant previously chose with select_in_box' }
  const { node } = await showCard(proposal, () => '', 'zh')
  const section = node.querySelector('.spec-card')!
  expect(section.textContent).toContain('已选构件数量: 0')
  expect(section.textContent).toContain(matchText.zh)
  expect(section.textContent).not.toContain('Selection size')
  expect(section.textContent).not.toContain('Same selection')
})

it('omits the count when only the assistant selection has a count', async () => {
  const { node } = await showCard({ ...zoomCard('en', true), selection_count: undefined }, () => '')
  const section = node.querySelector('.spec-card')!
  expect(section.textContent).toContain(matchText.en)
  expect(section.textContent).not.toContain('Selected elements:')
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
