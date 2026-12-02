/* POST /api/chat - the host loop's SSE stream from the designer's own model.

   chatEvents() yields every event of one turn (HostEvent, spec 10.10): the session
   id, what the host found for the message's picks (mentions), reply tokens, the spec
   card the model proposed, the execution the page reported, what the host did (stage,
   tool, usage), a model error, done.
   chatStream() is the older text-only view of the same stream (session / token /
   error) and stays as it was. */

import { apiStream } from './client'
import { EXTRA_ROLES, ROLES } from '../config'
import { serverReasons } from '../utils/errors'
import { MAX_PICKS } from '../types/hostv2'
import { uiText } from '../utils/strings'
import { adminHeaders, llmHeaders } from '../store'
import type {
  DesignerForm, ExecutionResult, HostEvent, HostRequest, MentionProblem, MentionReport, PlanStep, ReconcileResult, SpecError, TaskSpec,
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

export type ChatEvent =
  | { type: 'session'; id: string }
  | { type: 'token'; text: string }
  | { type: 'error'; detail: string }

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
  if (event === 'error') return { type: 'error', detail: errorDetail(parsed, data) }
  if (event === 'review') {
    if (!isRecord(parsed)) return null
    const { verdict, note, sent_back } = parsed
    if ((verdict !== 'pass' && verdict !== 'revise') || typeof note !== 'string'
      || (sent_back !== undefined && typeof sent_back !== 'boolean')) return null
    return { type: 'review', verdict, note, ...(sent_back === undefined ? {} : { sent_back }) }
  }
  if (event === 'spec') {
    if (!isRecord(parsed) || !isRecord(parsed.spec)) return null
    const spec: Extract<HostEvent, { type: 'spec' }> = {
      type: 'spec',
      spec: parsed.spec as unknown as TaskSpec,
      card: String(parsed.card ?? ''),
      errors: (Array.isArray(parsed.errors) ? parsed.errors : []) as SpecError[],
      reconcile: isRecord(parsed.reconcile) ? (parsed.reconcile as unknown as ReconcileResult) : null,
    }
    if (isRecord(parsed.reconcile_error) && typeof parsed.reconcile_error.error === 'string') {
      spec.reconcile_error = parsed.reconcile_error as { error: string; message?: string }
    }
    if (parsed.run === 'auto' || parsed.run === 'confirm') spec.run = parsed.run
    if (typeof parsed.run_reason === 'string') spec.run_reason = parsed.run_reason
    const ref = parsed.selection_reference
    if (isRecord(ref) && typeof ref.document_id === 'string' && typeof ref.stamp === 'string'
        && count(ref.count) !== null && isCounts(ref.categories)) {
      spec.selection_reference = { count: Number(ref.count), document_id: ref.document_id, stamp: ref.stamp,
        categories: ref.categories, categories_partial: ref.categories_partial === true }
    }
    const selected = parsed.assistant_selection
    if (isRecord(selected) && typeof selected.tool === 'string' && Array.isArray(selected.ids)
      && selected.ids.every(id => typeof id === 'string')) {
      spec.assistant_selection = { tool: selected.tool, count: count(selected.count), ids: selected.ids }
    }
    return spec
  }
  if (event === 'execution') {
    if (!isRecord(parsed)) return null
    return { type: 'execution', execution: parsed as unknown as ExecutionResult }
  }
  if (event === 'plan') {
    if (!isRecord(parsed) || typeof parsed.plan_id !== 'string' || !parsed.plan_id || !Array.isArray(parsed.steps)
      || !parsed.steps.length || !parsed.steps.every(isPlanStep)
      || new Set(parsed.steps.map(step => step.id)).size !== parsed.steps.length) return null
    return { type: 'plan', plan_id: parsed.plan_id, steps: parsed.steps,
      ...(typeof parsed.workflow === 'string' ? { workflow: parsed.workflow } : {}) }
  }
  if (event === 'mentions') return mentionsEvent(parsed)
  if (event === 'ask_selection' && isRecord(parsed) && typeof parsed.ask_id === 'string' && isRecord(parsed.selection)) {
    const { prompt, mode, category } = parsed.selection
    if (typeof prompt === 'string' && (mode === 'single' || mode === 'multiple' || mode === 'box')
      && (category === undefined || typeof category === 'string'))
      return { type: 'ask_selection', ask_id: parsed.ask_id, selection: { prompt, mode, category } }
  }
  if (event === 'missing_tool' && isRecord(parsed) && typeof parsed.request === 'string' && typeof parsed.question === 'string'
    && isRecord(parsed.choices)) {
    const { authoring, remote_mcp, dismiss } = parsed.choices
    if (typeof authoring === 'string' && typeof remote_mcp === 'string' && typeof dismiss === 'string')
      return { type: 'missing_tool', request: parsed.request, question: parsed.question, choices: { authoring, remote_mcp, dismiss } }
  }
  if (event === 'view_image' && isRecord(parsed)) {
    const { capture_id, width, height, view_name, png_base64 } = parsed
    if (typeof capture_id === 'string' && typeof view_name === 'string' && typeof png_base64 === 'string'
      && png_base64.length <= 1398104 && typeof width === 'number' && width > 0 && width <= 1600
      && typeof height === 'number' && height > 0)
      return { type: 'view_image', ...(typeof parsed.context_reason === 'string' ? {context_reason: parsed.context_reason} : {}), capture_id, width, height, view_name, png_base64 }
  }
  if (event === 'capture_context' && isRecord(parsed) && isRecord(parsed.states))
    return { type: 'capture_context', states: Object.fromEntries(Object.entries(parsed.states).filter(
      (entry): entry is [string, string] => typeof entry[1] === 'string')) }
  if (event === 'image_notice' && isRecord(parsed) && typeof parsed.reason === 'string')
    return { type: 'image_notice', reason: parsed.reason }
  if (event === 'questions') {
    if (!isRecord(parsed) || typeof parsed.ask_id !== 'string' || !Array.isArray(parsed.questions)
      || !parsed.questions.length || parsed.questions.length > 4
      || !parsed.questions.every(q => isRecord(q) && typeof q.id === 'string' && typeof q.text === 'string'
        && Array.isArray(q.options) && q.options.length >= 2 && q.options.length <= 6
        && q.options.every(o => isRecord(o) && typeof o.label === 'string'
          && ['string', 'number', 'boolean'].includes(typeof o.value)))) return null
    const preview = parsed.workflow_preview
    if (preview !== undefined && !(isRecord(preview) && typeof preview.summary === 'string'
      && Array.isArray(preview.steps) && preview.steps.every(s => isRecord(s)
        && typeof s.title === 'string' && typeof s.tool === 'string'))) return null
    return { type: 'questions', ask_id: parsed.ask_id, questions: parsed.questions as DesignerForm['questions'],
      workflow_preview: preview as DesignerForm['workflow_preview'] }
  }
  if (event === 'stage' || event === 'tool' || event === 'usage') return traceEvent(event, parsed)
  if (event === '' && typeof parsed === 'string') return { type: 'token', text: parsed }
  return null
}

function isPlanStep(value: unknown): value is PlanStep {
  return isRecord(value) && typeof value.id === 'string' && !!value.id
    && typeof value.title === 'string' && typeof value.status === 'string'
    && ['pending', 'proposed', 'done', 'failed', 'skipped'].includes(value.status)
    && (value.evidence_id === undefined || typeof value.evidence_id === 'string')
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/* event: mentions {resolved, not_found, invalid, unresolved, warnings?}; a list that is
   missing or not a list is empty, an entry that is not an object is dropped. */
function isCounts(value: unknown): value is Record<string, number> {
  return isRecord(value) && Object.values(value).every(n => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0)
}

function mentionsEvent(parsed: unknown): HostEvent | null {
  if (!isRecord(parsed)) return null
  const list = (key: string) => (Array.isArray(parsed[key]) ? parsed[key] : []).filter(isRecord)
  const problems = (key: string): MentionProblem[] => list(key).map(entry => ({
    kind: typeof entry.kind === 'string' ? entry.kind : null,
    id: entry.id,
    reason: typeof entry.reason === 'string' ? entry.reason : key,
  }))
  const event: Extract<HostEvent, { type: 'mentions' }> = {
    type: 'mentions',
    resolved: list('resolved') as unknown as MentionReport['resolved'],
    not_found: problems('not_found'), invalid: problems('invalid'), unresolved: problems('unresolved'),
  }
  if (isRecord(parsed.current_selection) && typeof parsed.current_selection.document_id === 'string' && count(parsed.current_selection.count) !== null)
    event.current_selection = { document_id: parsed.current_selection.document_id, count: Number(parsed.current_selection.count),
      ...(isCounts(parsed.current_selection.omitted) ? { omitted: parsed.current_selection.omitted } : {}) }
  if (Array.isArray(parsed.warnings)) event.warnings = parsed.warnings.filter((w): w is string => typeof w === 'string')
  return event
}

/* error.detail: message, then error, then the raw text (the bridge's {error, message?}
   bodies and the chat's {detail} frames both land here). */
function errorDetail(parsed: unknown, raw: string): string {
  if (isRecord(parsed)) {
    const reasons = serverReasons(parsed)
    if (reasons.length) return reasons.join('\n')
    if (typeof parsed.error === 'string' && parsed.error) return parsed.error
  }
  if (typeof parsed === 'string' && parsed) return parsed
  return raw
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
  const body: HostRequest = { session_id: request.session_id || null }
  if (request.message !== undefined) body.message = request.message
  if (request.execution !== undefined) body.execution = request.execution
  if (request.bridge !== undefined) body.bridge = request.bridge
  if (request.mentions?.length) {
    if (request.mentions.length > MAX_PICKS)
      throw new Error(uiText("This message picks {0} model items; at most {1} can go with one message. Remove some tags, then send.", request.mentions.length, MAX_PICKS))
    body.mentions = request.mentions
  }
  if (request.answers) body.answers = request.answers
  if (request.selection_answer) body.selection_answer = request.selection_answer
  if (request.sketch && request.message && request.bridge !== false && !request.answers && !request.selection_answer)
    body.sketch = request.sketch
  if (request.hidden_captures !== undefined) body.hidden_captures = request.hidden_captures
  if (request.current_selection && request.message && request.bridge !== false && !request.answers
      && !request.selection_answer && !request.execution) body.current_selection = request.current_selection
  if (request.mode !== undefined) body.mode = request.mode
  if (request.run !== undefined) body.run = request.run
  const resp = await apiStream('/api/chat', body, { ...llmHeaders(), ...(request.run === 'auto' ? adminHeaders() : {}) }, signal)
  const sid = resp.headers.get('X-Session-Id')
  if (sid) yield { type: 'session', id: sid }
  for await (const frame of sseFrames(resp.body!)) {
    const event = parseSseFrame(frame)
    if (!event) continue
    yield event.type === 'stage' ? { ...event, receivedAt: performance.now() } : event
    if (event.type === 'done' || event.type === 'error') return
  }
}

/* The text-only view: what the 0.1 Task page consumes. */
export async function* chatStream(
  message: string,
  sessionId: string,
  signal?: AbortSignal,
): AsyncGenerator<ChatEvent> {
  for await (const event of chatEvents({ message, session_id: sessionId || null }, signal)) {
    if (event.type === 'session' || event.type === 'token' || event.type === 'error') yield event
  }
}
