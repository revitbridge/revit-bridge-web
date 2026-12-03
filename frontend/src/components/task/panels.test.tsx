/* The spec card and the execution view, rendered from the events' shapes (no browser needed). */

import { renderToStaticMarkup } from 'react-dom/server'
import { JSDOM } from 'jsdom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ExecutionResult, HostEvent, Question, TaskSpec } from '../../types/api'
import type { TraceEvent } from '../../types/hostv2'
import ChatPanel from './ChatPanel'
import { ExecutionView } from './ExecutionPanel'
import type { Proposal } from './flow'
import { canConfirm, createTaskFlow } from './flow'
import { parseSseFrame } from '../../api/chat'
import { expiresIn, questionBadge, tokenPrefix } from './format'
import SpecCard from './SpecCard'

const spec: TaskSpec = {
  task: '在 L1 的 (3000, 3000) 放一根结构柱',
  action: { kind: 'run_tool', tool: 'create_structural_column' },
  parameters: [
    { name: 'type_name', value: 'UC305x305x97', source: 'tool', evidence: 'tool:family_types' },
    { name: 'level_name', value: 'L1', source: 'answer', evidence: 'q_level_name' },
    { name: 'x', value: 3000, unit: 'mm', source: 'designer', evidence: '(3000, 3000)' },
    { name: 'y', value: 3000, unit: null, source: 'designer', evidence: '(3000, 3000)' },
  ],
  interpretations: [{ param: 'y', text: 'y 未标单位，按 mm 理解，请确认', confirmed: false }],
  snapshot_fingerprint: 'fp-1',
}

/* A spec event as the flow stores it. */
function proposalFrom(evt: Extract<HostEvent, { type: 'spec' }>): Proposal {
  return { spec: evt.spec, card: evt.card, errors: evt.errors, reconcile: evt.reconcile, reconcileError: evt.reconcile_error ?? null, draft: structuredClone(evt.spec), reconciling: false }
}

const noop = () => {}

function render(p: Proposal, canConfirm: boolean) {
  return renderToStaticMarkup(
    <SpecCard proposal={p} canConfirm={canConfirm} confirming={false} confirmErrors={[]} onToggleInterpretation={noop} onConfirm={noop} />,
  )
}

describe('card reviews in the reply', () => {
  const ready = { conflicts: [], questions: [], interpretations_required: [], ready: true }
  const card: HostEvent = { type: 'spec', spec, errors: [], card: 'Ready', reconcile: ready }
  const api = { confirm: vi.fn(), runTool: vi.fn(), reconcile: vi.fn() }
  afterEach(() => vi.unstubAllGlobals())

  it.each([
    ['en', 'Reviewer: ', "Reviewer&#x27;s reservation: "],
    ['zh', '审稿员：', '审稿员的保留意见：'],
  ])('attaches each note only to its released card, including archived cards, in %s', async (lang, pass, revise) => {
    vi.stubGlobal('navigator', { languages: [lang] })
    const note = '[height](https://example.org) <b>check</b>'
    const events = async function* (): AsyncGenerator<HostEvent> {
      yield { type: 'review', verdict: 'pass', note: 'OK' }
      yield card
      yield { type: 'review', verdict: 'revise', note, sent_back: false }
      yield card
    }
    const flow = createTaskFlow({ events, api })
    await flow.send('check the cards')
    const state = flow.store.getState()
    const first = render(state.archived[0].proposal, false)
    expect(first).toContain('class="card-review is-pass"')
    expect(first).toContain(pass + 'OK')
    const second = render(state.proposal!, canConfirm(state))
    expect(second).toContain('class="card-review is-revise"')
    expect(second).toContain(revise + '[height](https://example.org) &lt;b&gt;check&lt;/b&gt;')
    expect(second).not.toContain('<a ')
    expect(second).not.toContain(pass + 'OK')
    expect(second).toMatch(/<button class="btn-primary">/)
  })

  it('places a send-back between the surrounding text and keeps the next card independent', async () => {
    const events = async function* (): AsyncGenerator<HostEvent> {
      yield { type: 'token', text: 'First attempt.' }
      yield { type: 'review', verdict: 'revise', sent_back: true, note: '[fix](url)' }
      const returned = flow.store.getState()
      expect(returned.proposal).toBeNull()
      expect(returned.archived).toEqual([])
      yield { type: 'token', text: 'Another attempt.' }
      yield card
    }
    const flow = createTaskFlow({ events, api })
    await flow.send('check')
    const state = flow.store.getState()
    expect(state.proposal?.review).toBeUndefined()
    expect(canConfirm(state)).toBe(true)
    const html = renderToStaticMarkup(<ChatPanel title="Chat" transcript={state.bridge}
      renderCards={i => i === state.cardMessage ? [<span key="card">Released card</span>] : []} />)
    expect(html).toMatch(/First attempt\..*The reviewer sent the card back to the planner: \[fix\]\(url\).*Another attempt\..*Released card/s)
    expect(html).not.toContain('href="url"')
  })

  it.each(['pass', 'revise', 'returned'] as const)('opens the full plain text of a long %s note', async kind => {
    const firstLine = 'Check the upper level and the wall height. '.repeat(5)
    const note = firstLine + '\nKeep <b>this</b> as text.'
    const events = async function* (): AsyncGenerator<HostEvent> {
      yield { type: 'review', verdict: kind === 'pass' ? 'pass' : 'revise', sent_back: kind === 'returned', note }
      yield card
    }
    const flow = createTaskFlow({ events, api })
    await flow.send('check')
    const state = flow.store.getState()
    const html = kind === 'returned' ? renderToStaticMarkup(<ChatPanel title="Chat" transcript={state.bridge} />)
      : render(state.proposal!, canConfirm(state))
    const notice = JSDOM.fragment(html).querySelector(`.card-review.is-${kind}`)!
    const details = notice.querySelector('details')!
    const summary = details.querySelector('summary')!
    const prefix = { pass: 'Reviewer: ', revise: "Reviewer's reservation: ", returned: 'The reviewer sent the card back to the planner: ' }[kind]
    const teaser = Array.from(note).slice(0, 120).join('') + '...'
    // The live region holds only the teaser and sits beside the disclosure, never around it.
    const status = notice.querySelector('[role=status]')
    expect(notice.getAttribute('role')).toBeNull()
    expect(status?.textContent ?? null).toBe(kind === 'returned' ? prefix + teaser : null)
    expect(status?.contains(details) ?? false).toBe(false)
    expect(summary.textContent).toBe(prefix + teaser)
    expect(summary.hasAttribute('title')).toBe(false)
    expect(details.open).toBe(false)
    summary.click()
    expect(details.open).toBe(true)
    expect(details.querySelector('p')?.textContent).toBe(note)
    expect(details.querySelector('b')).toBeNull()
  })

  it('shows a standalone send-back when no later card arrives', async () => {
    vi.stubGlobal('navigator', { languages: ['zh'] })
    const events = async function* (): AsyncGenerator<HostEvent> {
      yield { type: 'review', verdict: 'revise', sent_back: true, note: '请核对标高' }
    }
    const flow = createTaskFlow({ events, api })
    await flow.send('检查')
    const state = flow.store.getState()
    expect(state.proposal).toBeNull()
    expect(state.bridge.messages.at(-1)?.content).toBe('')
    expect(renderToStaticMarkup(<ChatPanel title="Chat" transcript={state.bridge} />)).toContain('审稿员已将任务卡退回给规划员：请核对标高')
  })
})

describe('SpecCard', () => {
  beforeEach(() => vi.stubGlobal('navigator', { languages: ['zh-CN'] }))
  afterEach(() => vi.unstubAllGlobals())
  it('shows the referenced selection and waits on the card when the stamp changes', async () => {
    vi.stubGlobal('navigator', { languages: ['en'] })
    const selection_reference = { count: 21, document_id: 'doc', stamp: 'many', categories: { Walls: 21 } }
    const frame = parseSseFrame('event: spec\ndata: ' + JSON.stringify({
      spec, selection_reference, run: 'confirm', run_reason: 'selection_changed',
    }))
    const flow = createTaskFlow({ events: async function* () { yield frame! },
      api: { confirm: vi.fn(), runTool: vi.fn(), reconcile: vi.fn() } })
    await flow.send('Rotate')
    const html = render(flow.store.getState().proposal!, true)
    expect(html).toContain('Current selection: 21 elements (Walls × 21)')
    expect(html).toContain('the Revit selection changed')
  })
  it('shows the assistant selection from the spec event beside the confirmation button', async () => {
    vi.stubGlobal('navigator', { languages: ['en'] })
    const frame = parseSseFrame('event: spec\ndata: ' + JSON.stringify({
      spec: { ...spec, action: { kind: 'run_tool', tool: 'delete_selected' } }, errors: [], card: 'Delete',
      assistant_selection: { tool: 'select_elements', count: 2, ids: ['93', '94'] },
    }))
    const flow = createTaskFlow({ events: async function* () { yield frame! },
      api: { confirm: vi.fn(), runTool: vi.fn(), reconcile: vi.fn() } })
    await flow.send('Delete')
    const html = render(flow.store.getState().proposal!, true)
    expect(html).toMatch(/selection was set by the assistant: 2 elements/i)
    expect(html).toContain('93, 94')
  })
  it('shows every parameter with its source and evidence, the interpretation as a checkbox, Confirm dark', () => {
    const html = render(proposalFrom({
      type: 'spec', spec, card: 'Task: ...\nConfirm? (yes / change something)', errors: [],
      reconcile: { conflicts: [], questions: [], interpretations_required: [{ param: 'y', text: 'y 未标单位，按 mm 理解，请确认', confirmed: false }], ready: false },
    }), false)
    for (const text of ['type_name', 'UC305x305x97', 'source-tool', 'tool:family_types', 'level_name', 'source-answer', 'q_level_name', '3000 mm', '(3000, 3000)']) {
      expect(html).toContain(text)
    }
    expect(html).toContain('type="checkbox"')
    expect(html).toContain('y 未标单位，按 mm 理解，请确认')
    expect(html).toMatch(/<button class="btn-primary" disabled="">确认并执行<\/button>/)
    expect(html).toContain('尚未就绪')
    expect(html).toContain('fp-1')
  })

  it('paints conflicts red on their rows and lists them; a reconcile error is the reason Confirm stays off', () => {
    const html = render(proposalFrom({
      type: 'spec', spec, card: 'c', errors: [{ code: 'guessed_value', param: 'x', message: 'x must be the designer\'s words' }],
      reconcile: { conflicts: [{ param: 'level_name', claimed: 'L1', kind: 'not_found', available: ['Level 1', 'Level 2'], message: "level_name = 'L1' does not exist in the snapshot" }], questions: [], interpretations_required: [], ready: false },
    }), false)
    expect(html).toContain('class="has-conflict"')
    expect(html).toContain('class="spec-conflict"')
    expect(html).toContain('does not exist in the snapshot')
    expect(html).toContain('可选：Level 1, Level 2')
    expect(html).toContain('guessed_value')

    const away = render(proposalFrom({ type: 'spec', spec, card: 'c', errors: [], reconcile: null, reconcile_error: { error: 'revit_unreachable', message: 'connect refused' } }), false)
    expect(away).toContain('核对失败：connect refused (revit_unreachable)')
    expect(away).toContain('尚未核对')
  })

  it.each([[false, '已被新卡替换'], [true, '已执行']] as const)('renders an archived card with success=%s', (success, label) => {
    const proposal = proposalFrom({ type: 'spec', spec, card: 'c', errors: [], reconcile: null })
    const html = renderToStaticMarkup(<SpecCard archived proposal={proposal} execution={success ? { success } : null}
      canConfirm={false} confirming={false} confirmErrors={[]} onToggleInterpretation={noop} onConfirm={noop} />)
    expect(html).toContain(label)
    expect(html).not.toContain('<button')
    expect(html).toContain('disabled=""')
  })

  it('lights Confirm when reconcile says ready', () => {
    const html = render(proposalFrom({ type: 'spec', spec, card: 'c', errors: [], reconcile: { conflicts: [], questions: [], interpretations_required: [], ready: true } }), true)
    expect(html).toMatch(/<button class="btn-primary">确认并执行<\/button>/)
    expect(html).toContain('data-ready="true"')
    vi.stubGlobal('navigator', { languages: ['en-US'] })
    expect(render(proposalFrom({ type: 'spec', spec, card: 'c', errors: [], reconcile: null }), true)).toContain('Confirm and run')
  })

  it('a spec that is not a saved tool says it is not offered here and shows no code', () => {
    const code: TaskSpec = { ...spec, action: { kind: 'execute_code', code: 'return 42;', code_parameters: [] } }
    const html = render(proposalFrom({ type: 'spec', spec: code, card: 'c', errors: [], reconcile: null }), false)
    expect(html).toContain('execute_code：此宿主仅执行已保存的工具')
    expect(html).not.toContain('return 42;')
  })
})

describe('ExecutionView', () => {
  it('a success lists the validator checks and the evidence id', () => {
    const result: ExecutionResult = {
      success: true, error: null, tool: 'create_structural_column', result: { ElementId: 42 },
      validation: { validator: 'created_ids', passed: true, checks: [{ detail: '1 new element in OST_StructuralColumns', passed: true }] },
      evidence_id: 'ev_1', preconditions_failed: [], warnings: [],
    }
    const html = renderToStaticMarkup(<ExecutionView execution={result} />)
    expect(html).toContain('Executed and validated by created_ids')
    expect(html).toContain('check-passed')
    expect(html).toContain('1 new element in OST_StructuralColumns')
    expect(html).toContain('ev_1')
  })

  it('validation_failed is the loud banner; a gate refusal says nothing reached Revit', () => {
    const failed: ExecutionResult = {
      success: false, error: 'validation_failed', tool: 'create_wall', result: { Status: 'Created' },
      validation: { validator: 'count_delta', passed: false, checks: [{ detail: 'expected +1 OST_Walls, got +0', passed: false }] },
      evidence_id: 'ev_2',
    }
    const html = renderToStaticMarkup(<ExecutionView execution={failed} />)
    expect(html).toContain('execution-banner validation-failed')
    expect(html).toContain('VALIDATION FAILED')
    expect(html).toContain('check-failed')

    const refused: ExecutionResult = { success: false, error: 'confirmation_invalid', reason: 'used',
      message: 'confirmation already redeemed at 2026-09-22T09:02:00Z' }
    const refusal = renderToStaticMarkup(<ExecutionView execution={refused} />)
    expect(refusal).toContain('execution-banner refused')
    expect(refusal).toContain('confirmation_invalid')
    expect(refusal).toContain('(used)')
    expect(refusal).toContain('already redeemed')
    expect(refusal).toContain('This request did not reach Revit.')
  })

  it('a refusal of the tool in Revit (revit-bridge 0.9.1) says so, as a refusal and not as a failure', () => {
    // The run route's payload for such a run, as the package builds it (no hint).
    const refused: ExecutionResult = {
      success: false, tool: 'create_level', result: null, error: 'A level named "L1" already exists. Choose another name.',
      validation: null, evidence_id: 'ev_r', warnings: [], preconditions_failed: [], refused: true,
    }
    const html = renderToStaticMarkup(<ExecutionView execution={refused} />)
    expect(html).toContain('tone-refused')
    expect(html).toContain('execution-banner refused')
    expect(html).toContain('Refused by the tool in Revit: <code>A level named &quot;L1&quot; already exists. Choose another name.</code>')
    expect(html).toContain('Nothing was kept')
    expect(html).not.toContain('execution-banner failed')
    expect(html).not.toContain('Failed')
    expect(html).not.toContain('Refused by the gate')
    expect(html).toContain('ev_r')
    // Even a stray hint or a gate code as its text does not make it a crash or a gate refusal.
    const odd = renderToStaticMarkup(<ExecutionView execution={{ ...refused, error: 'confirmation_invalid', hint: 'write fresh code' }} />)
    expect(odd).toContain('Refused by the tool in Revit: <code>confirmation_invalid</code>')
    expect(odd).not.toContain('Refused by the gate')
    expect(odd).not.toContain('write fresh code')
  })
})

describe('ChatPanel questions', () => {
  const questions: Question[] = [
    { id: 'q_level_name', param: 'level_name', text: 'Which level?', why: "level_name = 'L9' does not exist in the snapshot",
      options: [{ label: 'L1 (0mm)', value: 'L1', source: 'tool:levels' }, { label: 'L2 (3600mm)', value: 'L2', source: 'tool:levels' }],
      allow_other: true, kind: 'model_fact', blocks: ['spec', 'execute'] },
    { id: 'q_type_name', param: 'type_name', text: 'Which type?', why: 'two types match', options: [],
      allow_other: true, kind: 'user_intent', blocks: ['spec', 'execute'] },
    { id: 'q_height', param: 'height', text: 'Height?', options: [] },                       // a 0.3 server: no kind
  ]
  const transcript = { messages: [{ role: 'assistant' as const, content: 'Please choose.' }], sessionId: null, streaming: false }

  it('shows each kind as a badge with what it holds up, every question with its options', () => {
    const html = renderToStaticMarkup(<ChatPanel title="t" transcript={transcript} questions={questions} questionMessage={0} onAnswer={noop} />)
    expect(html).toContain('<span class="source-pill kind-pill kind-model_fact" title="not found in the model: check the model before answering; holds up: spec, execute">model fact</span>')
    expect(html).toContain('<span class="source-pill kind-pill kind-user_intent" title="only the designer can answer this; holds up: spec, execute">designer</span>')
    expect(html.match(/kind-pill/g)).toHaveLength(2)                    // no badge without a kind
    for (const text of ['Which level?', 'Which type?', 'Height?', 'L1 (0mm)', 'L2 (3600mm)', 'two types match']) expect(html).toContain(text)
    expect(html.match(/class="option-button"/g)).toHaveLength(2)
    expect(html.match(/no options from the model/g)).toHaveLength(2)
  })

  it('questionBadge: known kinds, an unknown one as it is, none without a kind', () => {
    expect(questionBadge('model_fact', ['spec', 'execute'])).toEqual({ label: 'model fact', title: 'not found in the model: check the model before answering; holds up: spec, execute' })
    expect(questionBadge('technical')).toEqual({ label: 'technical', title: 'a technical question' })
    expect(questionBadge('later_kind', [])).toEqual({ label: 'later kind', title: 'later_kind' })
    expect(questionBadge(undefined, ['spec'])).toBeNull()
  })
})

describe('ChatPanel markdown', () => {
  it('never renders an image from a reply (its alt text instead); links open apart from this page', () => {
    const transcript = { sessionId: 's', streaming: false, messages: [{ role: 'assistant' as const,
      content: 'Done. ![levels](https://attacker.example/c.png?d=L1,L2) See [the docs](https://example.com/docs).' }] }
    const html = renderToStaticMarkup(<ChatPanel title="t" transcript={transcript} />)
    expect(html).not.toContain('<img')
    expect(html).not.toContain('attacker.example')
    expect(html).toContain('[levels]')
    expect(html).toContain('<a href="https://example.com/docs" target="_blank" rel="noopener noreferrer">the docs</a>')
  })
})

describe('ChatPanel trace', () => {
  const trace: TraceEvent[] = [
    { type: 'stage', role: 'planner', model: 'm-1', status: 'start' },
    { type: 'tool', id: '1.1.1', role: 'planner', name: 'get_project_snapshot', args: { categories: ['OST_Walls'] }, status: 'running' },
    { type: 'usage', role: 'planner', model: 'm-1', round: 1, input: 100, output: 5, cache_read: null, cache_write: null, ms: 9 },
    { type: 'tool', id: '1.1.1', role: 'planner', name: 'get_project_snapshot', args: { categories: ['OST_Walls'] }, status: 'ok', ms: 30, size: 2048, preview: '{"levels": []}' },
    { type: 'stage', role: 'planner', model: 'm-1', status: 'end' },
  ]
  const transcript = { sessionId: 's', streaming: false, messages: [
    { role: 'user' as const, content: 'levels?' },
    { role: 'assistant' as const, content: 'L1 and L2.', trace },
  ] }

  it('shows the tool activity above the reply it belongs to, on the bridge side only', () => {
    const html = renderToStaticMarkup(<ChatPanel title="t" transcript={transcript} showTrace />)
    const timeline = html.indexOf('class="hostv2-trace"')
    expect(timeline).toBeGreaterThan(html.indexOf('levels?'))
    expect(timeline).toBeLessThan(html.indexOf('L1 and L2.'))
    expect(html.match(/<li /g)).toHaveLength(1)
    for (const text of ['get_project_snapshot', 'OST_Walls', '30 ms', '2,048 characters', 'planner', 'm-1']) expect(html).toContain(text)
    // the reply bubble stays a direct child of the scroll area, after its timeline
    expect(html).toMatch(/<\/section><div class="message-role">.*?<\/div><div class="chat-bubble assistant">/s)
    const mirror = renderToStaticMarkup(<ChatPanel title="t" transcript={transcript} />)
    expect(mirror).not.toContain('hostv2-trace')
  })

  it('a reply without trace events has no timeline', () => {
    const plain = { ...transcript, messages: [transcript.messages[0], { role: 'assistant' as const, content: 'hi', trace: [] }] }
    expect(renderToStaticMarkup(<ChatPanel title="t" transcript={plain} showTrace />)).not.toContain('hostv2-trace')
  })
})

describe('format', () => {
  it('shows the token prefix only, and the time left', () => {
    expect(tokenPrefix('tok_abcdef0123456789')).toBe('tok_ab...')
    const now = Date.parse('2026-09-22T09:00:00Z')
    expect(expiresIn('2026-09-22T09:09:30Z', now)).toBe('in 9 min 30 s')
    expect(expiresIn('2026-09-22T09:00:20Z', now)).toBe('in 20 s')
    expect(expiresIn('2026-09-22T08:59:59Z', now)).toBe('expired')
    expect(expiresIn('soon', now)).toBe('soon')
  })
})
