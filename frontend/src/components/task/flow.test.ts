import { describe, expect, it, vi } from 'vitest'
import type { HostEvent, HostRequest } from '../../types/api'
import { createTaskFlow, usageOf } from './flow'

async function* stream(...frames: HostEvent[]) { yield* frames }
const session: HostEvent = { type: 'session', id: 'thread-a' }
const spec: HostEvent = { type: 'spec', card: 'Create Roof', spec: { task: 'Create roof level',
  action: { kind: 'run_tool', tool: 'create_level' }, parameters: [], interpretations: [] },
  errors: [], reconcile: { ready: true, questions: [], conflicts: [], interpretations_required: [] } }
const done: HostEvent = { type: 'done' }
const usage: HostEvent = { type: 'usage', role: 'planner', model: 'test-model', round: 1,
  input: 5, output: 2, cache_write: null, cache_read: null, ms: 1 }

describe('harness chat streams', () => {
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
    await flow.decide(decision)
    await flow.decide(decision)
    expect(approve).toHaveBeenCalledExactlyOnceWith('thread-a', decision, expect.any(AbortSignal))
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
