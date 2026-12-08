import { createStore } from 'zustand/vanilla'
import { BridgeApiError } from '../../api/client'
import { httpChatErrorMessage } from '../../api/chat'
import type { ChatMessage, DesignerAnswers, ExecutionResult, HostEvent, HostRequest, SelectionState, SketchDraft, TaskSpec } from '../../types/api'
import type { Mention, UsageEvent } from '../../types/hostv2'
import { getErrorMessage, isAbortError } from '../../utils/errors'
import { uiText } from '../../utils/strings'
import { interruptOpen } from '../hostv2/trace/events'
import { pendingMentions, mentionRefs } from './mentions'
import { sketchRequest } from './sketch'

export type EventSource = (request: HostRequest, signal?: AbortSignal) => AsyncIterable<HostEvent>
export type Decision = 'approve' | 'decline'

export interface Transcript {
  messages: ChatMessage[]
  sessionId: string | null
  streaming: boolean
  selectionRevision?: number
}

const GATE_REFUSALS: readonly string[] = ['confirmation_required', 'confirmation_invalid']

/* A gate refusal: this request did not reach Revit. A pack that refused its
   input in Revit (refused: true) is never one, whatever its text says: it reached Revit and
   spent the token. */
export function isGateRefusal(result: ExecutionResult | null): boolean {
  return !!result && result.refused !== true && GATE_REFUSALS.includes(result.error ?? '')
}

/* revit-bridge 0.9.1: the pack refused its input in Revit; the add-in kept nothing. Read from the
   package's field, never from the text (which is the pack's own words, after its marker). */
export function isToolRefusal(result: ExecutionResult | null): boolean {
  return !!result && result.success !== true && result.refused === true
}

/* The values the token is bound to, exactly as the spec carries them (3000, not "3000"). */
export function paramsOf(spec: TaskSpec): Record<string, unknown> {
  return Object.fromEntries(spec.parameters.map(p => [p.name, p.value]))
}

/* The token usage of a transcript: the model calls of its latest turn (the last assistant
   message) and of the whole session, as the usage events reported them. */
export function usageOf(t: Transcript): { turn: UsageEvent[]; session: UsageEvent[] } {
  const replies = t.messages.filter(m => m.role === 'assistant')
  const calls = (m: ChatMessage) => (m.trace ?? []).filter((e): e is UsageEvent => e.type === 'usage')
  const first = replies.findLastIndex(m => !m.continuesTurn)
  return { turn: replies.slice(Math.max(first, 0)).flatMap(calls), session: replies.flatMap(calls) }
}

export function createTaskFlow(events: EventSource, approval: (sid: string, decision: Decision, cardId: string, signal?: AbortSignal) => AsyncIterable<HostEvent>) {
  const empty = () => ({ messages: [] as ChatMessage[], sessionId: null as string | null, streaming: false,
    card: -1, selectionRevision: 0, ended: false })
  const store = createStore(empty)
  let controller: AbortController | undefined
  const updateLast = (fn: (message: ChatMessage) => ChatMessage) => store.setState(s => ({
    messages: [...s.messages.slice(0, -1), fn(s.messages.at(-1)!)],
  }))

  async function consume(source: AsyncIterable<HostEvent>, decision?: Decision) {
    function showError(message: string, code?: string | null) {
      if (decision && (code === 'card_changed' || code === 'selection_changed' || code === 'not_ready')) {
        store.setState({ card: -1 })
      }
      if (decision && code === 'revit_unreachable') message = uiText('Could not reach Revit. Reconnect and retry this card.')
      updateLast(m => ({ ...m, content: [m.content, message].filter(Boolean).join('\n') }))
    }

    store.setState(s => ({ streaming: true, messages: [...s.messages, { role: 'assistant', content: '', continuesTurn: !!decision }] }))
    try {
      for await (const e of source) {
        switch (e.type) {
          case 'session':
            store.setState({ sessionId: e.id })
            break
          case 'token':
            updateLast(m => ({ ...m, content: m.content + e.text }))
            break
          case 'stage': case 'tool': case 'usage':
            if (!decision && e.type === 'stage' && e.status === 'start') store.setState({ card: -1 })
            updateLast(m => ({ ...m, trace: [...(m.trace ?? []), e] }))
            break
          case 'spec':
            store.setState({ card: e.card_id && e.reconcile?.ready && !e.errors.length ? store.getState().messages.length - 1 : -1 })
            updateLast(m => ({ ...m, proposal: e }))
            break
          case 'execution':
            store.setState({ card: -1 })
            updateLast(m => ({ ...m, receipt: e.execution }))
            break
          case 'questions':
            updateLast(m => ({ ...m, form: e }))
            break
          case 'context': case 'look':
            if (e.type === 'context' && (!e.data.selection_omitted || e.data.counts)) {
              store.setState(s => ({ messages: s.messages.map((m, i) => i === s.messages.length - 2 && m.mentions
                ? { ...m, mentions: m.mentions.map(pick => ({ ...pick, status: 'resolved' })) } : m) }))
            }
            updateLast(m => ({ ...m, [e.type === 'context' ? 'attachment' : 'look']: e.data }))
            break
          case 'error':
            showError(e.detail, e.code)
            return false
          case 'done':
            if (decision === 'decline') {
              store.setState({ card: -1 })
              updateLast(m => ({ ...m, content: uiText('Card declined.') }))
            }
        }
      }
      return true
    } catch (error) {
      if (error instanceof BridgeApiError && error.status === 404 && error.code === 'unknown_session') {
        store.setState(s => ({ sessionId: null, card: -1, ended: true,
          messages: s.messages.map(m => m.form && !m.answered ? { ...m, answered: 'invalid' } : m) }))
        updateLast(m => ({ ...m, content: uiText('This session ended. Your next message will start a new session.') }))
      } else if (!isAbortError(error)) {
        if (error instanceof BridgeApiError && error.body) showError(httpChatErrorMessage(error.body), error.code)
        else showError(getErrorMessage(error))
      }
      store.setState(s => ({ selectionRevision: s.selectionRevision + 1 }))
      return false
    } finally {
      updateLast(m => ({ ...m, trace: m.trace && interruptOpen(m.trace) }))
      store.setState({ streaming: false })
    }
  }

  async function send(text: string, mentions: Mention[] = [], answers?: DesignerAnswers, selection?: SelectionState, sketch?: SketchDraft) {
    const s = store.getState()
    if (s.streaming || !text.trim()) return
    controller = new AbortController()
    const request: HostRequest = { message: text, session_id: s.sessionId }
    if (answers) request.answers = answers
    if (selection) request.current_selection = selection
    if (sketch) request.sketch = sketchRequest(sketch)
    if (mentions.length) request.mentions = mentionRefs(mentions)
    const user: ChatMessage = { role: 'user', content: text, mentions: pendingMentions(mentions),
      currentSelection: selection?.count, sketch: sketch && { image: sketch.image, lines: sketch.lines.length, view_name: sketch.view_name } }
    const history = s.ended ? [] : s.messages
    store.setState({ ended: false, messages: [...history, user] })
    const previous = history.findLastIndex(m => !!m.form && !m.answered)
    const accepted = await consume(events(request, controller.signal))
    // A rejected submission leaves the form available for correction.
    if (previous >= 0 && accepted) {
      store.setState(s => ({ messages: s.messages.map((m, i) => i === previous ? { ...m, answered: answers ? 'form' : 'text' } : m) }))
    }
  }

  async function decide(decision: Decision, cardId: string) {
    const s = store.getState()
    if (s.streaming || !s.sessionId || s.messages[s.card]?.proposal?.card_id !== cardId) return
    controller = new AbortController()
    await consume(approval(s.sessionId, decision, cardId, controller.signal), decision)
  }
  return { store, send, decide, abort: () => controller?.abort(), reset: () => { if (!store.getState().streaming) store.setState(empty()) } }
}
