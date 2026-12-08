// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { chatEvents } from '../../api/chat'
import TaskPage from './TaskPage'

let root: Root
afterEach(() => { act(() => root.unmount()); vi.unstubAllGlobals(); localStorage.clear() })

const spec = { task: 'Roof', action: { kind: 'run_tool', tool: 'create_level' }, parameters: [], interpretations: [] }
const card = { card_id: 'displayed-roof', selection_count: 21, spec, reconcile: { ready: true }, errors: [], card: 'Create Roof' }
const approvalPath = '/api/chat/thread-1/approval'
const frame = (name: string, value: unknown) => 'event: ' + name + '\ndata: ' + JSON.stringify(value) + '\n\n'
const executed = frame('execution', { success: true, tool: 'create_level', evidence_id: 'proof-1' }) + 'data: "Roof created."\n\n'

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
  await act(async () => root.render(<TaskPage events={chatEvents} initialTool="create_level" />))
  await click(language === 'zh' ? '发送' : 'Send')
  expect(calls).toHaveLength(1)
  return { node, calls, button, click }
}

it.each([
  ['Confirm', 'executed', 'Roof created.'],
  ['Decline', 'declined', 'Card declined.'],
  ['Confirm', 'card_changed', 'This card is out of date. Review the latest card.'],
  ['Decline', 'card_changed', 'This card is out of date. Review the latest card.'],
  ['Confirm', 'selection_changed', 'The selection changed. Select the elements again.'],
])('posts the displayed card on %s and renders %s', async (label, outcome, message) => {
  const { node, calls, button, click } = await showCard(card, () => outcome === 'executed' ? executed
    : outcome === 'declined' ? '' : frame('error', { code: outcome }))
  expect(node.textContent).toContain('Create Roof')
  expect(node.querySelector('.spec-card')?.textContent?.match(/Selected elements: 21/g)).toHaveLength(1)
  expect(node.textContent).not.toContain('Selection set by the assistant')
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

it.each([
  ['en', 'Selected elements: 21', 'Selection set by the assistant in this conversation (select_in_box)'],
  ['zh', '已选构件数量: 21', '本次对话中由助手设置的选择 (select_in_box)'],
])('shows selection.set_by beside the count once in %s', async (language, count, origin) => {
  const ids = Array.from({ length: 21 }, (_, i) => i + 100)
  const display = ids.slice(0, 20).join(', ') + ' (+1 more; 21 from the current selection)'
  const proposal = { ...card, spec: { ...spec, language: 'en',
    parameters: [{ name: 'element_ids', value: ids.join(','), display, source: 'tool', evidence: 'tool:current_selection' }],
    selection: { document_id: 'doc', element_ids: ids, set_by: { tool: 'select_in_box', count: 21 } } },
    card: language === 'en' ? card.card : card.card + '\nSelected elements: 21\nSelection set by the assistant in this conversation (select_in_box)\nPack defaults: angle=90' }
  const { node } = await showCard(proposal, () => '', language)
  const section = node.querySelector('.spec-card')!
  expect(section.textContent?.split(count)).toHaveLength(2)
  expect(section.textContent?.split(origin)).toHaveLength(2)
  expect(Array.from(section.querySelectorAll('p')).find(p => p.textContent === count)?.nextElementSibling?.textContent).toBe(origin)
  if (language === 'zh') {
    expect(section.textContent).not.toContain('Selection set by the assistant')
    expect(section.textContent).not.toContain('Selected elements:')
    expect(section.textContent).toContain('Pack defaults: angle=90')
  }
  expect(section.querySelector('tbody')?.textContent).toContain(display)
  expect(section.textContent).not.toContain(ids.join(','))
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
