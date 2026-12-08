import { describe, expect, it, vi } from 'vitest'
import type { HostEvent, HostRequest } from '../../types/api'
import { approvalEvents, chatEvents } from '../../api/chat'
import { createTaskFlow, usageOf } from './flow'

async function* stream(...frames: HostEvent[]) { yield* frames }
const session: HostEvent = { type: 'session', id: 'thread-a' }
const spec: HostEvent = { type: 'spec', card_id: 'roof-card', card: 'Create Roof', spec: { task: 'Create roof level',
  action: { kind: 'run_tool', tool: 'create_level' }, parameters: [], interpretations: [] },
  errors: [], reconcile: { ready: true, questions: [], conflicts: [], interpretations_required: [] } }
const done: HostEvent = { type: 'done' }
const usage: HostEvent = { type: 'usage', role: 'planner', model: 'test-model', round: 1,
  input: 5, output: 2, cache_write: null, cache_read: null, ms: 1 }

describe('harness chat streams', () => {
  it('only accepts decisions for a rendered card with its own id', async () => {
    const send = vi.fn()
      .mockReturnValueOnce(stream(session, { ...spec, card_id: undefined }, done))
      .mockReturnValueOnce(stream(session, spec, done))
    const approval = vi.fn(() => stream(done))
    const flow = createTaskFlow(send, approval)
    await flow.send('Card without an id')
    expect(flow.store.getState().card).toBe(-1)
    await flow.send('Roof')
    await flow.decide('approve', 'older-card')
    expect(approval).not.toHaveBeenCalled()
    await flow.decide('decline', 'roof-card')
    expect(approval).toHaveBeenCalledOnce()
  })

  it('shows a localized busy message on HTTP 503 sessions_full', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ error: 'sessions_full', message: 'diagnostic' }, { status: 503 })))
    vi.stubGlobal('navigator', { languages: ['zh'] })
    try {
      const flow = createTaskFlow(chatEvents, approvalEvents)
      await flow.send('Start a session')
      expect(flow.store.getState().messages.at(-1)?.content).toBe('主机繁忙, 请稍后重试.')
    } finally { vi.unstubAllGlobals() }
  })

  it.each(['unknown_mention', 'device_required', 'chat_busy', 'selection_unavailable', 'selection_busy',
    'invalid_args', 'too_many_elements', 'new_host_code'])('shows the HTTP host message for %s', async code => {
    const message = 'Host explanation for ' + code
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ error: code, message, detail: 'diagnostic' }, { status: 422 })))
    try {
      const flow = createTaskFlow(chatEvents, approvalEvents)
      await flow.send('Inspect')
      expect(flow.store.getState().messages.at(-1)?.content).toBe(message)
    } finally { vi.unstubAllGlobals() }
  })

  it.each([undefined, null, 7, '', '  '])('uses the localized HTTP fallback without a host message (%s)', async message => {
    vi.stubGlobal('navigator', { languages: ['zh'] })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ error: 'new_host_code', message, detail: 'diagnostic' }, { status: 422 })))
    try {
      const flow = createTaskFlow(chatEvents, approvalEvents)
      await flow.send('Inspect')
      expect(flow.store.getState().messages.at(-1)?.content).toBe('本轮对话未能完成.')
    } finally { vi.unstubAllGlobals() }
  })

  it.each(['http', 'stream'])('retires a card already decided in another tab (%s)', async transport => {
    const refusal = transport === 'http' ? Response.json({ error: 'not_ready' }, { status: 422 })
      : new Response('event: error\ndata: {"code":"not_ready"}\n\nevent: done\ndata: [DONE]\n\n')
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(refusal))
    try {
      const flow = createTaskFlow(() => stream(session, spec, done), approvalEvents)
      await flow.send('Create Roof')
      await flow.decide('approve', 'roof-card')
      expect(flow.store.getState().card).toBe(-1)
      expect(flow.store.getState().messages.at(-1)?.content).toBe('There is no ready card to confirm.')
      expect(flow.store.getState().messages.at(-1)?.receipt).toBeUndefined()
    } finally { vi.unstubAllGlobals() }
  })

  it('keeps explicit picks pending when only the selection omission reached the page', async () => {
    const send = () => stream(session, { type: 'context', data: { selection_omitted: true } },
      { type: 'error', detail: 'Could not reach Revit.' }, done)
    const flow = createTaskFlow(send, () => stream(done))
    await flow.send('Inspect', [{ kind: 'element', id: 4, name: 'Wall' }])
    expect(flow.store.getState().messages[0].mentions?.[0].status).toBe('pending')
    expect(flow.store.getState().messages[1].attachment?.selection_omitted).toBe(true)
  })

  it.each([[404, 'unknown_element'], [409, 'unknown_session']] as const)(
    'keeps the thread after HTTP %s with %s', async (status, error) => {
      const fetch = vi.fn()
        .mockResolvedValueOnce(new Response('event: done\ndata: [DONE]\n\n', { headers: { 'X-Session-Id': 'active' } }))
        .mockResolvedValueOnce(Response.json({ error }, { status }))
      vi.stubGlobal('fetch', fetch)
      try {
        const flow = createTaskFlow(chatEvents, approvalEvents)
        await flow.send('First request')
        await flow.send('Continue')
        expect(flow.store.getState().sessionId).toBe('active')
        expect(flow.store.getState().messages.at(-1)?.content).toBe(error === 'unknown_element'
          ? 'The element could not be found.' : 'The turn could not be completed.')
      } finally { vi.unstubAllGlobals() }
    })

  it.each(['turn', 'approval'])('recovers from an expired %s session on the next send', async route => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response('event: spec\ndata: ' + JSON.stringify(spec) + '\n\nevent: done\ndata: [DONE]\n\n',
        { headers: { 'X-Session-Id': 'expired' } }))
      .mockResolvedValueOnce(Response.json({ error: 'unknown_session' }, { status: 404 }))
      .mockResolvedValueOnce(new Response('event: done\ndata: [DONE]\n\n', { headers: { 'X-Session-Id': 'fresh' } }))
    vi.stubGlobal('fetch', fetch)
    try {
      const flow = createTaskFlow(chatEvents, approvalEvents)
      await flow.send('First request')
      if (route === 'turn') await flow.send('Continue')
      else await flow.decide('approve', 'roof-card')
      expect(fetch.mock.calls[1][0]).toBe(route === 'turn' ? '/api/chat' : '/api/chat/expired/approval')
      expect(flow.store.getState().sessionId).toBeNull()
      expect(flow.store.getState().messages.at(-1)?.content).toBe('This session ended. Your next message will start a new session.')
      expect(flow.store.getState().card).toBe(-1)
      await flow.send('Start again')
      expect(JSON.parse(fetch.mock.calls[2][1].body).session_id).toBeNull()
      expect(flow.store.getState().sessionId).toBe('fresh')
      expect(flow.store.getState().messages.map(m => m.content)).toEqual(['Start again', ''])
    } finally { vi.unstubAllGlobals() }
  })

  it.each(['approve', 'decline'] as const)('sends the current card decision once: %s', async decision => {
    const send = vi.fn(() => stream(session, spec, usage, done))
    const result = { success: true, evidence_id: 'proof' }
    const approve = vi.fn(() => decision === 'approve'
      ? stream(session, { type: 'execution', execution: result }, { type: 'token', text: 'Created Roof.' }, done)
      : stream(session, done))
    const flow = createTaskFlow(send, approve)
    await flow.send('Create Roof')
    expect(approve).not.toHaveBeenCalled()
    expect(flow.store.getState().messages[1].proposal).toEqual(spec)
    expect(usageOf(flow.store.getState()).session).toEqual([usage])
    await flow.decide(decision, 'roof-card')
    await flow.decide(decision, 'roof-card')
    expect(approve).toHaveBeenCalledExactlyOnceWith('thread-a', decision, 'roof-card', expect.any(AbortSignal))
    expect(send).toHaveBeenCalledTimes(1)
    expect(flow.store.getState().messages.at(-1)?.content).toBe(decision === 'approve' ? 'Created Roof.' : 'Card declined.')
    expect(flow.store.getState().messages.at(-1)?.receipt).toEqual(decision === 'approve' ? result : undefined)
  })

  it('continues a form on the same thread and sends only the selected attachment identities', async () => {
    const send = vi.fn<(req: HostRequest) => AsyncIterable<HostEvent>>(() => stream(session, { type: 'context', data: { elements: 1 } },
      { type: 'questions', ask_id: 'ask', questions: [] }, done))
    const flow = createTaskFlow(send, () => stream(done))
    await flow.send('Inspect', [{ kind: 'element', id: 4, name: 'Wall', document_id: 'doc' }])
    expect(send.mock.calls[0][0].mentions).toEqual([{ kind: 'element', id: 4, document_id: 'doc' }])
    expect(flow.store.getState().messages[0].mentions?.[0].status).toBe('resolved')
    const answers = { ask_id: 'ask', items: [{ id: 'level', value: 'Roof', label: 'Roof' }] }
    send.mockImplementationOnce(() => stream(session, { type: 'stage', role: 'planner', model: 'test', status: 'start' },
      { type: 'token', text: 'OK' }, done))
    await flow.send('Roof', [], answers)
    expect(send.mock.calls[1][0]).toMatchObject({ session_id: 'thread-a', answers })
    expect(flow.store.getState().messages[1].answered).toBe('form')
    flow.reset()
    expect(flow.store.getState().sessionId).toBeNull()
  })
})
