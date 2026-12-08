// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { chatEvents } from '../../api/chat'
import TaskPage from './TaskPage'

afterEach(() => { vi.unstubAllGlobals(); localStorage.clear() })

it.each(['Confirm', 'Decline'])('posts %s on the thread and renders its SSE response', async label => {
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
      ? frames('context', { selection_omitted: true }) + frames('spec', { card: 'Create Roof', spec, reconcile: { ready: true }, errors: [] })
      : label === 'Confirm'
        ? frames('execution', { success: true, tool: 'create_level', evidence_id: 'proof-1' }) + 'data: "Roof created."\n\n'
        : ''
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
    expect(node.textContent).toContain('The current Revit selection could not be read and was omitted.')
    await act(async () => button(label)!.click())
    expect(calls[1]).toEqual(['/api/chat/thread-1/approval', { decision: label === 'Confirm' ? 'approve' : 'decline' }])
    expect(calls).toHaveLength(2)
    if (label === 'Confirm') {
      expect(node.textContent).toContain('proof-1')
      expect(node.textContent).toContain('Roof created.')
    } else expect(node.textContent).toContain('Card declined.')
    expect(button('Confirm')).toBeUndefined()
  } finally { act(() => root.unmount()) }
})
