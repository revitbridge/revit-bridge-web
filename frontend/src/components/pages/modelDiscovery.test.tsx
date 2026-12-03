// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { loadRuntimeConfig } from '../../config'
import { endpoint } from '../connect/modelLibrary'
import ModelSettings from './ModelSettings'

const base = 'https://provider.example/v1'
const host = 'https://host.example/v1'
const key = 'test-key-123456789012'
const profile = { base_url: host, model: 'host-model', key_set: true, key_tail: null }
const saved = { ...profile, base_url: base, name: 'Studio', source: 'saved', api: 'chat', vision: false, shadowed: false }
const details = { configured: true, models: { planner: profile }, saved: {}, library: [saved] }
let root: Root

async function mount(language = 'en', library = [saved]) {
  vi.useFakeTimers()
  // jsdom's document never has focus; the page under test is the focused tab unless a test says otherwise.
  if (!vi.isMockFunction(document.hasFocus)) vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  localStorage.setItem('rb_language', language)
  const writes = vi.spyOn(Storage.prototype, 'setItem')
  type Request = { init: RequestInit; body: Record<string, unknown>; reply: (response: Response) => void }
  const requests: Request[] = []
  const saves: Record<string, unknown>[] = []
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === '/config.json') return Response.json({ features: { mode: 'local' } })
    if (url === endpoint) return Response.json({ ...details, library })
    if (url === endpoint + '/discover' && init?.method === 'POST') {
      return new Promise<Response>(reply => requests.push({ init, body: JSON.parse(String(init.body)), reply }))
    }
    if (url === endpoint + '/library/Test' && init?.method === 'PUT') {
      saves.push(JSON.parse(String(init.body)))
      return Response.json(details)
    }
    throw new Error('Unexpected request')
  })
  vi.stubGlobal('fetch', fetch)
  await loadRuntimeConfig()
  const node = document.createElement('div')
  document.body.append(node)
  root = createRoot(node)
  await act(async () => root.render(<ModelSettings />))
  const form = node.querySelector('.library-fields')!
  const button = (label: string) => [...node.querySelectorAll('button')].find(b => b.textContent === label)!
  return { requests, saves, writes, button,
    name: form.querySelector<HTMLInputElement>('[pattern]')!, url: form.querySelector<HTMLInputElement>('[type=url]')!,
    key: form.querySelector<HTMLInputElement>('[type=password]')!, model: form.querySelector<HTMLInputElement>('[list]')!,
    status: form.querySelector('[role=status]')!, list: form.querySelector('datalist')! }
}

afterEach(() => {
  act(() => root.unmount())
  document.body.replaceChildren()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  localStorage.clear()
})

function enter(input: HTMLInputElement, value: string) {
  act(() => {
    input.focus()
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}
const tick = (ms = 600) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
async function click(button: HTMLButtonElement) {
  act(() => button.focus())
  await act(async () => button.click())
}
const result = (...ids: string[]) => Response.json({ models: ids.map(id => ({ id, created: null, owned_by: null })), truncated: false })

it('keeps the model and API labels in adjacent form grid cells', async () => {
  const page = await mount()
  const gridItems = page.model.form!.querySelectorAll(':scope > :not(datalist)')
  expect(gridItems[2]).toBe(page.model.labels![0])
  expect(gridItems[3].matches('label:has(> select)')).toBe(true)
})

it('waits for blur before sending a typed key, even across long pauses at valid URLs', async () => {
  const page = await mount()
  enter(page.key, key)
  enter(page.url, 'https://provider')
  await tick(2000)
  expect(page.requests).toHaveLength(0)
  enter(page.url, base)
  await tick(2000)
  expect(page.requests).toHaveLength(0)
  act(() => page.url.blur())
  await tick(599)
  expect(page.requests).toHaveLength(0)
  await tick(1)
  expect(page.requests.map(request => request.body)).toEqual([{ base_url: base, api_key: key }])
})

it('sends nothing when the address input is blurred by leaving the page', async () => {
  const page = await mount()
  enter(page.key, key)
  enter(page.url, 'https://provider')
  const hasFocus = vi.mocked(document.hasFocus).mockReturnValue(false)
  act(() => page.url.blur())
  await tick(2000)
  expect(page.requests).toHaveLength(0)
  // Back on the page with the input focused again: still typing.
  hasFocus.mockReturnValue(true)
  act(() => { page.url.focus(); window.dispatchEvent(new Event('focus')) })
  enter(page.url, base)
  await tick(2000)
  expect(page.requests).toHaveLength(0)
  // Leaving the page and coming back to another control counts as having left the address.
  hasFocus.mockReturnValue(false)
  act(() => page.url.blur())
  await tick(2000)
  expect(page.requests).toHaveLength(0)
  hasFocus.mockReturnValue(true)
  act(() => { page.key.focus(); window.dispatchEvent(new Event('focus')) })
  await tick(600)
  expect(page.requests.map(request => request.body)).toEqual([{ base_url: base, api_key: key }])
})

it('debounces the key after URL blur, cancels changes, ignores stale replies and saves a freely typed name', async () => {
  const page = await mount()
  enter(page.name, 'Test')
  enter(page.url, base)
  act(() => page.url.blur())
  await tick()
  expect(page.requests).toHaveLength(0)
  enter(page.key, 'test-key-first')
  await tick(599)
  expect(page.requests).toHaveLength(0)
  await tick(1)
  expect(page.status.textContent).toBe('Looking up models...')
  const first = page.requests[0]
  enter(page.key, key)
  expect(first.init.signal?.aborted).toBe(true)
  await tick()
  const second = page.requests[1]
  enter(page.url, base + '/other')
  expect(second.init.signal?.aborted).toBe(true)
  expect(page.status.textContent).toBe('')
  act(() => page.url.blur())
  await tick()
  const current = page.requests[2]
  expect(current.body).toEqual({ base_url: base + '/other', api_key: key })
  expect(current.init).toMatchObject({ redirect: 'error', cache: 'no-store' })
  await act(async () => current.reply(Response.json({ models: [
    { id: 'z-new', created: 20, owned_by: 'studio' }, { id: 'a-old', created: 1, owned_by: null }], truncated: false })))
  await act(async () => { first.reply(result('stale')); second.reply(Response.json({}, { status: 502 })) })
  expect(page.status.textContent).toBe('2 models available')
  expect(page.model.value).toBe('')
  expect(page.model.list).toBe(page.list)
  expect([...page.list.options].map(option => [option.value, option.label])).toEqual([['z-new', 'z-new - studio'], ['a-old', 'a-old']])
  await click(page.button('Refresh models'))
  enter(page.model, 'hand-typed')
  await act(async () => page.requests[3].reply(result('only')))
  expect(page.model.value).toBe('hand-typed')
  await click(page.button('Add entry'))
  expect(page.saves).toEqual([{ base_url: base + '/other', model: 'hand-typed', api_key: key, api: 'chat', vision: false }])
  expect(page.writes).not.toHaveBeenCalled()
})

it('uses the saved entry until its key or address changes', async () => {
  const page = await mount()
  await click(page.button('Edit'))
  expect(page.key.value).toBe('')
  await tick()
  expect(page.requests[0].body).toEqual({ entry: 'Studio' })
  enter(page.key, key)
  await tick()
  expect(page.requests[1].body).toEqual({ base_url: base, api_key: key })
  enter(page.url, host)
  enter(page.key, '')
  await tick()
  expect(page.requests[2].body).toEqual({ base_url: host })
  expect(page.writes).not.toHaveBeenCalled()
})

it('looks up an entry on a host endpoint when the form opens without a stored entry key', async () => {
  const page = await mount('en', [{ ...saved, base_url: host, key_set: false }])
  await click(page.button('Edit'))
  await tick(599)
  expect(page.requests).toHaveLength(0)
  await tick(1)
  expect(page.requests.map(request => request.body)).toEqual([{ entry: 'Studio' }])
})

it('refreshes immediately when clicked from the URL input and cancels the blur timer', async () => {
  const page = await mount()
  enter(page.key, key)
  enter(page.url, base)
  await click(page.button('Refresh models'))
  expect(page.requests.map(request => request.body)).toEqual([{ base_url: base, api_key: key }])
  await tick()
  expect(page.requests).toHaveLength(1)
})

it('looks up a host endpoint automatically and lets Refresh ask a keyless endpoint immediately', async () => {
  const page = await mount()
  enter(page.url, 'bad')
  enter(page.key, key)
  await tick()
  expect(page.requests).toHaveLength(0)
  expect(page.button('Refresh models').disabled).toBe(true)
  enter(page.key, '')
  enter(page.url, host + '/')
  act(() => page.url.blur())
  await tick()
  expect(page.requests[0].body).toEqual({ base_url: host + '/' })
  await act(async () => page.requests[0].reply(result('single')))
  expect(page.model.value).toBe('single')
  enter(page.url, base)
  expect(page.list.options).toHaveLength(0)
  expect(page.status.textContent).toBe('')
  await click(page.button('Refresh models'))
  expect(page.requests[1].body).toEqual({ base_url: base })
  await tick()
  expect(page.requests).toHaveLength(2)
})

const readError = ["The endpoint's model list could not be read: type the model name.", '无法读取此接口的模型列表，请输入模型名称。']
const errors = {
  unauthorized: ['The key was not accepted by this endpoint.', '此接口未接受该密钥。'],
  not_found: ['This endpoint does not list its models: type the model name.', '此接口不提供模型列表，请输入模型名称。'],
  timeout: ['The endpoint took too long to reply. Try again or type the model name.', '接口响应超时，请重试或输入模型名称。'],
  unreachable: ['The endpoint could not be reached. Check the URL or type the model name.', '无法连接到接口，请检查地址或输入模型名称。'],
  invalid_reply: readError, too_large: readError, redirect: readError,
}

it.each(['en', 'zh'])('shows the count, cutoff and each failure hint in %s and can save after failure', async language => {
  const page = await mount(language)
  const zh = language === 'zh'
  const refresh = page.button(zh ? '刷新模型列表' : 'Refresh models')
  enter(page.name, 'Test')
  enter(page.url, host)
  enter(page.model, 'manual')
  await tick()
  expect(page.status.textContent).toBe(zh ? '正在查询模型...' : 'Looking up models...')
  await act(async () => page.requests[0].reply(result('one', 'two')))
  expect(page.status.textContent).toBe(zh ? '有 2 个可用模型' : '2 models available')
  await click(refresh)
  await act(async () => page.requests.at(-1)!.reply(result('one')))
  expect(page.status.textContent).toBe(zh ? '有 1 个可用模型' : '1 model available')
  await click(refresh)
  const models = Array.from({ length: 500 }, (_, i) => ({ id: String(i), created: i, owned_by: null }))
  await act(async () => page.requests.at(-1)!.reply(Response.json({ models, truncated: true })))
  expect(page.status.textContent).toBe(zh ? '有 500 个可用模型，仅显示前 500 个' : '500 models available, list cut at 500')
  for (const [reason, labels] of Object.entries(errors)) {
    await click(refresh)
    await act(async () => page.requests.at(-1)!.reply(Response.json({ error: 'models_unavailable', reason }, { status: 502 })))
    expect(page.status.textContent).toBe(labels[zh ? 1 : 0])
  }
  await click(page.button(zh ? '添加条目' : 'Add entry'))
  expect(page.saves[0]?.model).toBe('manual')
  expect(page.writes).not.toHaveBeenCalled()
})
