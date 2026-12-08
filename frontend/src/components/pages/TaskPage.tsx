import { useState } from 'react'
import { useStore } from 'zustand'
import { approvalEvents, chatEvents } from '../../api/chat'
import { useSessionStore } from '../../store'
import { textIn, uiText } from '../../utils/strings'
import type { HostEvent } from '../../types/api'
import { TokenPanel } from '../hostv2/trace'
import ChatPanel from '../task/ChatPanel'
import { ExecutionView } from '../task/ExecutionPanel'
import { createTaskFlow, usageOf, type EventSource } from '../task/flow'
import { SpecTable } from '../task/SpecCard'
import type { SelectionSupport } from '../task/useSelectionState'

let shared: { device: string; flow: ReturnType<typeof createTaskFlow> } | undefined

type Props = { initialTool?: string; events?: EventSource; support?: SelectionSupport }

function CardText({ proposal }: { proposal: Extract<HostEvent, { type: 'spec' }> }) {
  const { card, spec, selection_count, assistant_selection } = proposal
  const count = selection_count ?? assistant_selection?.count
  if (count === undefined) return <p>{card}</p>
  const labels: [string, string | number][] = [['Selected elements: {0}', count]]
  if (assistant_selection) labels.push(['Selection set by the assistant in this conversation ({0})', assistant_selection.tool])
  // The harness may already have included these lines before the card notes.
  const embedded = labels.map(([key, value]) => textIn(spec.language ?? 'en', key, value))
  const body = card.split('\n').filter(line => !embedded.includes(line)).join('\n')
  return <>{body && <p>{body}</p>}{labels.map(([key, value]) => <p key={key}>{uiText(key, value)}</p>)}</>
}

function Conversation({ initialTool, events, support, device }: Props & { device: string }) {
  const [flow] = useState(() => {
    if (events) return createTaskFlow(events, approvalEvents)
    if (shared?.device !== device) shared = { device, flow: createTaskFlow(chatEvents, approvalEvents) }
    return shared.flow
  })
  const state = useStore(flow.store)
  return <div className="chat-workspace"><ChatPanel title={uiText("Conversation")} transcript={state} support={support}
    initialInput={initialTool ? uiText('Use the {0} tool.', initialTool) : ''} context={<></>}
    onSubmitForm={(text, answers) => flow.send(text, [], answers)}
    footer={state.messages.length > 0 && <TokenPanel title={uiText("Tokens")} {...usageOf(state)} />}
    stop={state.streaming && <button type="button" onClick={flow.abort}>{uiText("Stop")}</button>}
    renderCards={index => {
      const message = state.messages[index]
      const p = message.proposal
      const cardId = p?.card_id
      return [
        p && <section key="spec" className="spec-card"><h3>{p.spec.action.tool}</h3>
          <SpecTable spec={p.spec} conflicts={p.reconcile?.conflicts} /><CardText proposal={p} />
          {p.errors.map((error, i) => <p role="status" key={i}>{error.message}</p>)}
          {p.reconcile_error && <p role="status">{p.reconcile_error.message ?? p.reconcile_error.error}</p>}
          {index === state.card && cardId && p.reconcile?.ready && <div className="toolbar">
            <button className="btn-primary" disabled={state.streaming} onClick={() => void flow.decide('approve', cardId)}>{uiText('Confirm')}</button>
            <button disabled={state.streaming} onClick={() => void flow.decide('decline', cardId)}>{uiText('Decline')}</button></div>}</section>,
        message.receipt && <ExecutionView key="execution" execution={message.receipt} />,
        message.attachment?.selection_omitted === true && <p key="selection" role="status">
          {uiText('The current Revit selection could not be read and was omitted.')}</p>,
        ...[message.attachment, message.look].map((data, i) => data && <details key={i}><summary>{uiText(i ? 'View' : 'Attached context')}</summary><pre>{JSON.stringify(data, null, 2)}</pre></details>),
      ]
    }}
    onSend={(text, picks, selection, sketch) => flow.send(text, picks, undefined, selection, sketch)}
    sketching showTrace disabled={state.streaming} onReset={flow.reset}
    hint={uiText("Describe the task, or type @ to attach an item from Revit.")} /></div>
}

export default function TaskPage(props: Props) {
  const device = useSessionStore(s => s.deviceId) || 'local'
  return <Conversation key={device} device={device} {...props} />
}
