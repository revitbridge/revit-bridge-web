import { apiStream } from './client'
import { EXTRA_ROLES, ROLES } from '../config'
import { MAX_PICKS } from '../types/hostv2'
import { uiText } from '../utils/strings'
import { adminHeaders, llmHeaders } from '../store'
import type {
  ApiErrorBody, ChatSpec, DesignerForm, ExecutionResult, HostEvent, HostRequest, SpecError,
} from '../types/api'
import type { Role, ToolEvent } from '../types/hostv2'

const TRACE_ROLES: readonly string[] = [...ROLES, ...EXTRA_ROLES]
const TOOL_STATES: readonly string[] = ['running', 'ok', 'error']

const isRole = (value: unknown): value is Role => typeof value === 'string' && TRACE_ROLES.includes(value)

/* A count as the server sent it (tokens, ms, characters): an integer from 0 to 2**53, the
   server's own limit. Anything else (null, absent, text, a fraction, larger) is unknown -
   null, never 0. */
const MAX_COUNT = 2 ** 53
const count = (value: unknown): number | null =>
  typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= MAX_COUNT ? value : null

/* event: stage / tool / usage (plan 2.2); null when the frame is not one of them or is malformed. */
function traceEvent(event: string, parsed: unknown): HostEvent | null {
  if (!isRecord(parsed) || !isRole(parsed.role)) return null
  const role = parsed.role
  const model = typeof parsed.model === 'string' ? parsed.model : ''
  if (event === 'stage') {
    if (parsed.status !== 'start' && parsed.status !== 'end') return null
    return { type: 'stage', role, model, status: parsed.status }
  }
  if (event === 'tool') {
    const id = parsed.id
    if ((typeof id !== 'string' && typeof id !== 'number') || typeof parsed.status !== 'string'
      || !TOOL_STATES.includes(parsed.status)) return null
    const tool: ToolEvent = {
      type: 'tool', id: String(id), role, name: String(parsed.name ?? ''),
      args: isRecord(parsed.args) ? parsed.args : {}, status: parsed.status as ToolEvent['status'],
    }
    const ms = count(parsed.ms)
    const size = count(parsed.size)
    if (ms !== null) tool.ms = ms
    if (size !== null) tool.size = size
    if (typeof parsed.preview === 'string') tool.preview = parsed.preview
    if (isRecord(parsed.read) && typeof parsed.read.name === 'string' && isRecord(parsed.read.result)) {
      tool.read = { name: parsed.read.name, result: parsed.read.result }
    }
    if (typeof parsed.error === 'string') tool.error = parsed.error
    return tool
  }
  return {
    type: 'usage', role, model, round: count(parsed.round) ?? 0,
    input: count(parsed.input), output: count(parsed.output),
    cache_read: count(parsed.cache_read), cache_write: count(parsed.cache_write),
    ms: count(parsed.ms) ?? 0,
  }
}

const errorMessages = new Map([
  ['revit_unreachable', 'Could not reach Revit.'],
  ['invalid_spec', 'The task card is invalid.'],
  ['not_ready', 'There is no ready card to confirm.'],
  ['turn_in_progress', 'A turn is already in progress.'],
  ['selection_changed', 'The selection changed. Select the elements again.'],
  ['card_changed', 'This card is out of date. Review the latest card.'],
  ['sessions_full', 'The host is busy. Try again shortly.'],
  ['images_disabled', 'Image input is disabled.'],
  ['no_vision_model', 'No vision model is available.'],
  ['unknown_element', 'The element could not be found.'],
])

const streamErrorMessages = new Map(errorMessages).set('too_many_elements', 'Attach at most 200 distinct elements per turn.')
const turnFailed = 'The turn could not be completed.'

export function httpChatErrorMessage(body: ApiErrorBody): string {
  const known = errorMessages.get(body.error)
  if (known) return uiText(known)
  return typeof body.message === 'string' && body.message.trim() ? body.message : uiText(turnFailed)
}

// The formatted card has structural newlines. Its individual spec fields must fit on one line.
function hasUnexpectedCardBreaks(spec: Record<string, unknown>): boolean {
  const unsafe = (value: unknown) => typeof value === 'string' && /[\p{Cc}\u2028\u2029]/u.test(value)
  return unsafe(spec.task)
    || (Array.isArray(spec.parameters) && spec.parameters.some(p => isRecord(p) && unsafe(p.display)))
    || (Array.isArray(spec.interpretations) && spec.interpretations.some(i => isRecord(i) ? Object.values(i).some(unsafe) : unsafe(i)))
    || (Array.isArray(spec.steps) && spec.steps.some(unsafe))
    || (isRecord(spec.selection) && isRecord(spec.selection.set_by) && unsafe(spec.selection.set_by.tool))
}

/* One SSE block ("event: x\ndata: y" or just "data: y") to an event; null for a blank,
   comment or malformed block. Pure, so it is unit-tested without fetch. */
export function parseSseFrame(frame: string): HostEvent | null {
  let event = ''
  const dataLines: string[] = []
  for (const rawLine of frame.split('\n')) {
    const line = rawLine.replace(/\r$/, '')
    if (line.startsWith('event:')) event = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.startsWith('data: ') ? line.slice(6) : line.slice(5))
  }
  if (dataLines.length === 0) return null
  const data = dataLines.join('\n')
  if (data.trim() === '[DONE]' || event === 'done') return { type: 'done' }
  let parsed: unknown
  try { parsed = JSON.parse(data) } catch { parsed = undefined }
  if (event === 'error') {
    const code = isRecord(parsed) && typeof parsed.code === 'string' ? parsed.code : undefined
    const message = code === 'card_changed' && isRecord(parsed) && parsed.pending === false
      ? 'The tool changed before approval. Ask again for a new card.'
      : streamErrorMessages.get(code ?? '') ?? turnFailed
    return { type: 'error', code, detail: uiText(message) }
  }
  if ((event === 'context' || event === 'look') && isRecord(parsed)) return { type: event, data: parsed }
  if (event === 'spec') {
    if (!isRecord(parsed) || !isRecord(parsed.spec)) return null
    const spec: Extract<HostEvent, { type: 'spec' }> = {
      type: 'spec',
      spec: parsed.spec as unknown as ChatSpec,
      card: String(parsed.card ?? ''),
      errors: (Array.isArray(parsed.errors) ? parsed.errors : []) as SpecError[],
      reconcile: isRecord(parsed.reconcile) && typeof parsed.reconcile.ready === 'boolean'
        ? { ...parsed.reconcile, ready: parsed.reconcile.ready } : null,
    }
    if (typeof parsed.card_id === 'string') spec.card_id = parsed.card_id
    if (hasUnexpectedCardBreaks(parsed.spec)) {
      spec.errors.push({ code: 'unexpected_line_breaks', param: null,
        message: uiText('This card contains unexpected line breaks and cannot be approved. Ask again.') })
    }
    if (isRecord(parsed.reconcile_error) && typeof parsed.reconcile_error.error === 'string') {
      spec.reconcile_error = parsed.reconcile_error as { error: string; message?: string }
    }
    return spec
  }
  if (event === 'execution') {
    if (!isRecord(parsed)) return null
    return { type: 'execution', execution: parsed as unknown as ExecutionResult }
  }
  if (event === 'questions') {
    if (!isRecord(parsed) || typeof parsed.ask_id !== 'string' || !Array.isArray(parsed.questions)
      || !parsed.questions.length || parsed.questions.length > 4
      || !parsed.questions.every(q => isRecord(q) && typeof q.id === 'string' && typeof q.text === 'string'
        && Array.isArray(q.options) && q.options.length >= 2 && q.options.length <= 6
        && q.options.every(o => isRecord(o) && typeof o.label === 'string'
          && ['string', 'number', 'boolean'].includes(typeof o.value)))) return null
    return { type: 'questions', ask_id: parsed.ask_id, questions: parsed.questions as DesignerForm['questions'] }
  }
  if (event === 'stage' || event === 'tool' || event === 'usage') return traceEvent(event, parsed)
  if (event === '' && typeof parsed === 'string') return { type: 'token', text: parsed }
  return null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

async function* sseFrames(body: ReadableStream<Uint8Array>): AsyncGenerator<string> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let cut = buffer.indexOf('\n\n')
    while (cut >= 0) {
      yield buffer.slice(0, cut)
      buffer = buffer.slice(cut + 2)
      cut = buffer.indexOf('\n\n')
    }
  }
  if (buffer.trim()) yield buffer
}

export async function* chatEvents(request: HostRequest, signal?: AbortSignal): AsyncGenerator<HostEvent> {
  if (request.mentions && request.mentions.length > MAX_PICKS) throw new Error(uiText("This message picks {0} model items; at most {1} can go with one message. Remove some tags, then send.", request.mentions.length, MAX_PICKS))
  yield* streamEvents('/api/chat', { ...request, mentions: request.mentions?.length ? request.mentions : undefined }, signal)
}

export async function* approvalEvents(sessionId: string, decision: 'approve' | 'decline', cardId: string, signal?: AbortSignal) {
  yield* streamEvents(`/api/chat/${encodeURIComponent(sessionId)}/approval`, { decision, card_id: cardId }, signal)
}

async function* streamEvents(path: string, body: unknown, signal?: AbortSignal): AsyncGenerator<HostEvent> {
  const resp = await apiStream(path, body, { ...llmHeaders(), ...adminHeaders() }, signal)
  const sid = resp.headers.get('X-Session-Id')
  if (sid) yield { type: 'session', id: sid }
  for await (const frame of sseFrames(resp.body!)) {
    const event = parseSseFrame(frame)
    if (!event) continue
    yield event
    if (event.type === 'done') return
  }
}
