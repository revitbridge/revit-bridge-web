import { roleLabel, uiText } from '../../../utils/strings'
import type { UsageEvent } from '../../../types/hostv2'
import { sumUsage, type UsageTotal } from './events'
import './trace.css'

// A count the provider did not report is '-', as on the Token page - never 0.
const format = (value: number | null) => value === null ? '-' : value.toLocaleString('en-US')
const rate = (value: number | null) => value === null ? '-' : `${(value * 100).toFixed(1)}%`

function UsageRow({ total, role, showRole, model }: { total: UsageTotal; role: string; showRole: boolean; model?: string }) {
  return (
    <tr data-role={role}>
      {showRole && <th scope="row">{roleLabel(role)}</th>}
      {model !== undefined && <td data-label={uiText('Model')}>{model}</td>}
      <td data-label={uiText("Input")}>{format(total.input)}</td>
      <td data-label={uiText("Cache read")}>{format(total.cache_read)}</td>
      <td data-label={uiText("Hit rate")}>{rate(total.cache_hit_rate)}</td>
      <td data-label={uiText("Cache write")}>{format(total.cache_write)}</td>
      <td data-label={uiText("Output")}>{format(total.output)}</td>
      <td data-label={uiText("Calls")}>{total.calls}</td>
    </tr>
  )
}

function UsageColumn({ title, events }: { title: string; events: UsageEvent[] }) {
  const total = sumUsage(events)
  const byModel = new Map<string, UsageEvent[]>()
  for (const event of events) {
    const key = JSON.stringify([event.role, event.model])
    const group = byModel.get(key)
    if (group) group.push(event)
    else byModel.set(key, [event])
  }
  const showRole = byModel.size > 1 || events.some(event => event.role !== 'planner')
  return (
    <section className="hostv2-token-column" aria-label={title}>
      <h3>{title}</h3>
      <table className="hostv2-token-table">
        <caption className="hostv2-trace-sr-only">{title} {uiText("token usage")}</caption>
        <thead><tr>
          {showRole && <th scope="col">{uiText("Role")}</th>}
          {events.length > 0 && <th scope="col">{uiText('Model')}</th>}
          <th scope="col">{uiText("Input")}</th>
          <th scope="col">{uiText("Cache read")}</th>
          <th scope="col">{uiText("Hit rate")}</th>
          <th scope="col">{uiText("Cache write")}</th>
          <th scope="col">{uiText("Output")}</th>
          <th scope="col">{uiText("Calls")}</th>
        </tr></thead>
        <tbody>
          {showRole && [...byModel].map(([key, calls]) => (
            <UsageRow key={key} role={calls[0].role} model={calls[0].model} showRole total={sumUsage(calls)} />
          ))}
          <UsageRow total={total} role="Total" showRole={showRole} model={showRole ? '' : events[0]?.model} />
        </tbody>
      </table>
    </section>
  )
}

export function TokenPanel({ turn, session, title = 'Tokens' }: { turn: UsageEvent[]; session: UsageEvent[]; title?: string }) {
  const turnTotal = sumUsage(turn)
  const sessionTotal = sumUsage(session)
  return (
    <details className="hostv2-tokens">
      <summary>
        <strong>{uiText(title)}</strong>
        <span className="hostv2-token-summary">{uiText("This turn:")} {format(turnTotal.input)} {uiText("in /")} {format(turnTotal.output)} {uiText("out (")}{turnTotal.calls} {uiText("calls)")}{' | '}{uiText("Session:")} {format(sessionTotal.input)} {uiText("in /")} {format(sessionTotal.output)} {uiText("out (")}{sessionTotal.calls} {uiText("calls)")}</span>
      </summary>
      <div className="hostv2-token-columns">
        <UsageColumn title={uiText("This turn")} events={turn} />
        <UsageColumn title={uiText("This session")} events={session} />
      </div>
    </details>
  )
}

export default TokenPanel
