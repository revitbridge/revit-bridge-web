import { useState } from 'react'
import { useStore } from 'zustand'
import { approvalEvents, chatEvents } from '../../api/chat'
import { useSessionStore } from '../../store'
import { uiText } from '../../utils/strings'
import { TokenPanel } from '../hostv2/trace'
import ChatPanel from '../task/ChatPanel'
import { ExecutionView } from '../task/ExecutionPanel'
import { createTaskFlow, usageOf, type EventSource } from '../task/flow'
import { SpecTable } from '../task/SpecCard'
import type { SelectionSupport } from '../task/useSelectionState'

let shared: { device: string; flow: ReturnType<typeof createTaskFlow> } | undefined

type Props = { initialTool?: string; events?: EventSource; support?: SelectionSupport }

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
        p && <section key="spec" className="spec-card"><h3>{p.spec.task}</h3>
          <p><code>{p.spec.action.tool ?? p.spec.action.kind}</code></p>
          <SpecTable spec={p.spec} conflicts={p.reconcile?.conflicts} />
          {p.spec.interpretations?.map((item, i) => <p key={i}>{item.confirmed ? '[x]' : '[ ]'} {item.text}</p>)}
          {!!p.spec.steps?.length && <ol>{p.spec.steps.map((step, i) => <li key={i}>{step}</li>)}</ol>}
          {p.selection_count !== undefined && <p>{uiText('Selected elements: {0}', p.selection_count)}</p>}
          {p.assistant_selection && <p>{uiText('Matches the selection the assistant set with {0} in this conversation', p.assistant_selection.tool)}</p>}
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
