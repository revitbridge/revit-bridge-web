// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import * as client from '../../api/client'
import type { ChatMessage } from '../../types/api'
import ChatPanel from './ChatPanel'

const container = document.createElement('div')
let root: ReturnType<typeof createRoot>
const onSend = vi.fn()
const picked = { kind: 'element', id: 7, name: 'Door', document_id: 'doc' }
beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  HTMLElement.prototype.scrollTo = vi.fn()
  HTMLDialogElement.prototype.showModal = function () { this.open = true }
  HTMLDialogElement.prototype.close = function () { this.open = false }
  document.body.append(container)
  root = createRoot(container)
})
afterEach(() => {
  act(() => root.unmount())
  container.remove()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})
function render(messages: ChatMessage[] = [], props: Partial<Parameters<typeof ChatPanel>[0]> = {}) {
  act(() => root.render(<ChatPanel title="Task" transcript={{ messages, sessionId: 'session', streaming: false }}
    onSend={onSend} {...props} />))
}
async function click(text: string) {
  const button = [...container.querySelectorAll('button')].find(b => b.textContent === text)
  expect(button).toBeDefined()
  await act(async () => button!.click())
}

const tick = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
function edit() {
  const input = container.querySelector('textarea')!
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, 'Inspect')
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}
it.each([true, false])('shows the verified selection and honors removal %s on send', async remove => {
  const selection = { count: 3, stamp: 'walls', document_id: 'doc' }
  const fetch = vi.spyOn(client, 'apiFetch').mockResolvedValue(selection)
  render([], { support: 'ready' })
  await tick()
  expect(container.textContent).toContain('3 selected in Revit')
  expect(container.textContent).not.toContain('Select in Revit')
  expect(fetch.mock.calls.map(c => c[0])).toEqual(['/api/v1/bridge/selection-state'])
  if (remove) await click('Current selection ×')
  edit()
  await click('Send')
  expect(onSend.mock.calls[0]).toEqual(remove ? ['Inspect', []] : ['Inspect', [], selection])
})
it('pauses while hidden or streaming and backs off failed native state reads', async () => {
  const fetch = vi.spyOn(client, 'apiFetch').mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValue({ count: 0, stamp: 'empty', document_id: 'doc' })
  render([], { support: 'ready' })
  await tick()
  await tick(2000)
  expect(fetch).toHaveBeenCalledTimes(1)
  await tick(2000)
  expect(container.textContent).toContain('0 selected in Revit')
  expect(container.textContent).not.toContain('Current selection ×')
  await tick(2000)
  expect(fetch).toHaveBeenCalledTimes(3)
  const hide = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
  act(() => document.dispatchEvent(new Event('visibilitychange')))
  await tick(6000)
  expect(fetch).toHaveBeenCalledTimes(3)
  hide.mockReturnValue(false)
  render([], { support: 'ready', disabled: true })
  await tick(6000)
  expect(fetch).toHaveBeenCalledTimes(3)
})
it('takes legacy selection manually, without polling', async () => {
  const fetch = vi.spyOn(client, 'apiFetch').mockResolvedValue({ items: [picked] })
  render([], { support: 'legacy' }); await tick(5000)
  expect(fetch).not.toHaveBeenCalled()
  await click('Take current selection')
  await click('Send')
  expect(onSend).toHaveBeenCalledWith('@element:Door#7', [picked])
})
it('refreshes the chip on a stale send and attaches only the new identity', async () => {
  const state = { count: 21, stamp: 'walls', document_id: 'doc' }
  const latest = { ...state, stamp: 'doors', count: 33 }
  const fetch = vi.spyOn(client, 'apiFetch').mockResolvedValueOnce(state).mockResolvedValueOnce(latest)
  render([], { support: 'ready' })
  await tick()
  edit()
  await click('Send')
  expect(onSend).toHaveBeenCalledWith('Inspect', [], state)
  render([], { support: 'ready', transcript: { messages: [], sessionId: 'session', streaming: false, selectionRevision: 1 } })
  expect(container.textContent).not.toContain('21 selected')
  await tick()
  expect(fetch).toHaveBeenCalledTimes(2)
  expect(container.textContent).toContain('33 selected in Revit')
  edit()
  await click('Send')
  expect(onSend).toHaveBeenLastCalledWith('Inspect', [], latest)
})
it('keeps the live selection out of a submitted form and reconciler option', async () => {
  vi.spyOn(client, 'apiFetch').mockResolvedValue({ count: 5, stamp: 'walls', document_id: 'doc' })
  const submit = vi.fn(), option = vi.fn()
  const options = [{ label: 'North', value: 1 }, { label: 'South', value: 2 }]
  const q = { id: 'dir', text: 'Direction?', options, multiple: false, allow_other: false }
  render([{ role: 'assistant', content: '', form: { ask_id: 'q', questions: [q] } }],
    { support: 'ready', onSubmitForm: submit })
  await tick()
  expect(container.textContent).toContain('5 selected in Revit')
  act(() => container.querySelector<HTMLInputElement>('input[type=radio]')!.click())
  act(() => container.querySelector<HTMLButtonElement>('form button')!.click())
  expect(submit.mock.calls[0]).toHaveLength(2)
  render([{ role: 'assistant', content: '' }], { support: 'ready', questions: [{ ...q, param: 'dir', why: '' }],
    questionMessage: 0, onAnswer: option })
  await click('North')
  expect(option.mock.calls[0]).toHaveLength(2)
})
