import { uiText } from '../../utils/strings'
import type { TaskSpec } from '../../types/api'
import { browserLanguage } from '../../utils/language'
import { showValue } from './format'

export function SpecTable({ spec, conflicts = [], defaults = [] }: {
  spec: TaskSpec
  conflicts?: Array<Record<string, unknown>>
  defaults?: Array<{ name: string; value: unknown; unit?: string | null }>
}) {
  const zh = browserLanguage() === 'zh'
  return (
    <div className="table-scroll"><table className="spec-table">
      <thead>
        <tr><th>{uiText("Parameter")}</th><th>{uiText("Value")}</th><th>{uiText("Source")}</th><th>{uiText("Evidence")}</th></tr>
      </thead>
      <tbody>
        {spec.parameters.length === 0 && defaults.length === 0 && <tr><td colSpan={4} className="muted">{uiText("no parameters")}</td></tr>}
        {spec.parameters.map(p => (
          <tr key={p.name} className={conflicts.some(c => c.param === p.name) ? 'has-conflict' : undefined}>
            <td className="mono">{p.name}</td>
            <td className="mono">{p.evidence === 'tool:current_selection' && p.display
              ? p.display : showValue(p.value) + (p.unit ? ` ${p.unit}` : '')}</td>
            <td><span className={`source-pill source-${p.source}`}>{uiText(p.source)}</span></td>
            <td className="evidence">{p.evidence}</td>
          </tr>
        ))}
        {defaults.map(d => (
          <tr key={`default-${d.name}`}>
            <td className="mono">{d.name}</td>
            <td className="mono">{uiText("default")} {JSON.stringify(d.value)}{d.unit ? ` ${d.unit}` : ''}{zh ? '' : uiText(" will be used")}</td>
            <td><span className="source-pill source-default">{uiText("default")}</span></td>
            <td className="evidence">{uiText("not in the spec: the tool fills it")}</td>
          </tr>
        ))}
      </tbody>
    </table></div>
  )
}
