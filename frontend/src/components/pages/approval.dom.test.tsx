// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { chatEvents } from '../../api/chat'
import TaskPage from './TaskPage'

afterEach(() => { vi.unstubAllGlobals(); localStorage.clear() })

it.each([
  ['Confirm', 'executed'], ['Decline', 'declined'],
  ['Confirm', 'card_changed'], ['Decline', 'card_changed'], ['Confirm', 'selection_changed'],
])('posts the displayed card on %s and renders %s', async (label, outcome) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  localStorage.setItem('rb_language', 'en')
  HTMLElement.prototype.scrollTo = vi.fn()
  const calls: [string, unknown][] = []
  function frames(name: string, value: unknown) { return 'event: ' + name + '\ndata: ' + JSON.stringify(value) + '\n\n' }
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.endsWith('/tools') || url.endsWith('/host-functions')) return Response.json([])
    if (!url.startsWith('/api/chat')) return Response.json({}, { status: 503 })
    calls.push([url, JSON.parse(String(init?.body))])
    const spec = { task: 'Roof', action: { kind: 'run_tool', tool: 'create_level' }, parameters: [], interpretations: [] }
    const body = url === '/api/chat'
      ? frames('context', { selection_omitted: true }) + frames('spec', {
        card_id: 'displayed-roof', selection_count: 21, spec, reconcile: { ready: true }, errors: [],
        card: outcome === 'executed' ? 'Create Roof\nSelected elements: 21' : 'Create Roof',
      })
      : outcome === 'executed' ? frames('execution', { success: true, tool: 'create_level', evidence_id: 'proof-1' }) + 'data: "Roof created."\n\n'
      : outcome === 'declined' ? '' : frames('error', { code: outcome })
    return new Response(body + 'event: done\ndata: [DONE]\n\n', { headers: { 'X-Session-Id': 'thread-1' } })
  })
  const node = document.createElement('div')
  const root = createRoot(node)
  const button = (name: string) => Array.from(node.querySelectorAll('button')).find(b => b.textContent === name)
  try {
    await act(async () => root.render(<TaskPage events={chatEvents} initialTool="create_level" />))
    await act(async () => button('Send')!.click())
    expect(calls).toHaveLength(1)
    expect(node.textContent).toContain('Create Roof')
    expect(node.querySelector('.spec-card')?.textContent?.match(/Selected elements: 21/g)).toHaveLength(1)
    expect(node.textContent).toContain('The current Revit selection could not be read and was omitted.')
    await act(async () => button(label)!.click())
    expect(calls[1]).toEqual(['/api/chat/thread-1/approval', { decision: label === 'Confirm' ? 'approve' : 'decline', card_id: 'displayed-roof' }])
    expect(calls).toHaveLength(2)
    if (outcome === 'executed') {
      expect(node.textContent).toContain('proof-1')
      expect(node.textContent).toContain('Roof created.')
    } else if (outcome === 'declined') {
      expect(node.textContent).toContain('Card declined.')
    } else {
      expect(node.textContent).toContain(outcome === 'card_changed'
        ? 'This card is out of date. Review the latest card.' : 'The selection changed. Select the elements again.')
      expect(node.querySelector('.execution-banner')).toBeNull()
      expect(node.textContent).not.toContain('Card declined.')
    }
    expect(button('Confirm')).toBeUndefined()
  } finally { act(() => root.unmount()) }
})
