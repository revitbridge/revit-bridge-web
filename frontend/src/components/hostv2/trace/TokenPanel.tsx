import { EXTRA_ROLES } from '../../../config'
import { roleLabel, uiText } from '../../../utils/strings'
import type { Role, UsageEvent } from '../../../types/hostv2'
import { sumUsage, type UsageTotal } from './events'
import './trace.css'

const roles: Role[] = ['analyst', 'scout', 'looker', 'planner', 'reviewer', 'supervisor']
// A count the provider did not report is '-', as on the Token page - never 0.
const format = (value: number | null) => value === null ? '-' : value.toLocaleString('en-US')
const rate = (value: number | null) => value === null ? '-' : `${(value * 100).toFixed(1)}%`

function UsageRow({ total, role, model }: { total: UsageTotal; role?: Role | 'Total'; model?: string }) {
  return (
    <tr data-role={EXTRA_ROLES.find(extra => extra === role)}>
      {role && <th scope="row">{roleLabel(role)}{model !== undefined && <small> - {model}</small>}</th>}
      <td data-label={uiText("Input")}>{format(total.input)}</td>
      <td data-label={uiText("Cache read")}>{format(total.cache_read)}</td>
      <td data-label={uiText("Hit rate")}>{rate(total.cache_hit_rate)}</td>
      <td data-label={uiText("Cache write")}>{format(total.cache_write)}</td>
      <td data-label={uiText("Output")}>{format(total.output)}</td>
      <td data-label={uiText("Calls")}>{total.calls}</td>
    </tr>
  )
}

function RoleRows({ role, events, splitByModel }: { role: Role; events: UsageEvent[]; splitByModel: boolean }) {
  if (!events.length) return null
  if (!splitByModel) return <UsageRow role={role} total={sumUsage(events)} />

  const byModel = new Map<string, UsageEvent[]>()
  for (const event of events) {
    const group = byModel.get(event.model)
    if (group) group.push(event)
    else byModel.set(event.model, [event])
  }
  return [...byModel].map(([model, calls]) => (
    <UsageRow key={model} role={role} model={byModel.size > 1 ? model : undefined} total={sumUsage(calls)} />
  ))
}

function UsageColumn({ title, events }: { title: string; events: UsageEvent[] }) {
  const total = sumUsage(events)
  const showRole = events.some(event => event.role !== 'planner')
  const splitByModel = events.some(event => EXTRA_ROLES.some(role => role === event.role))
  return (
    <section className="hostv2-token-column" aria-label={title}>
      <h3>{title}</h3>
      <table className="hostv2-token-table">
        <caption className="hostv2-trace-sr-only">{title} {uiText("token usage")}</caption>
        <thead><tr>
          {showRole && <th scope="col">{uiText("Role")}</th>}
          <th scope="col">{uiText("Input")}</th>
          <th scope="col">{uiText("Cache read")}</th>
          <th scope="col">{uiText("Hit rate")}</th>
          <th scope="col">{uiText("Cache write")}</th>
          <th scope="col">{uiText("Output")}</th>
          <th scope="col">{uiText("Calls")}</th>
        </tr></thead>
        <tbody>
          {showRole && roles.map(role => (
            <RoleRows key={role} role={role} events={events.filter(event => event.role === role)} splitByModel={splitByModel} />
          ))}
          <UsageRow total={total} role={showRole ? 'Total' : undefined} />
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
