/* Panel 5: the token, the run, the validator's checks - and the tamper demo:
   one value changed after confirmation is confirmation_invalid. */

import { uiText } from '../../utils/strings'
import type { ExecutionResult } from '../../types/api'
import ExecResult from '../shared/ExecResult'
import { isGateRefusal, isToolRefusal } from './flow'

export function ExecutionView({ execution }: { execution: ExecutionResult }) {
  const validation = execution.validation ?? null
  const validationFailed = !execution.success && validation !== null && !validation.passed
  const refusal = isGateRefusal(execution)
  const toolRefused = isToolRefusal(execution)
  const preconditions = execution.preconditions_failed ?? []
  const tone = execution.success ? 'ok' : refusal || toolRefused ? 'refused' : 'failed'
  const showHint = refusal || (typeof execution.error === 'string' && execution.error.includes('Cannot change the active view'))

  return (
    <div className={`execution-view tone-${tone}`} data-testid="execution-view">
      {refusal && (
        <div className="execution-banner refused">{uiText("Refused by the gate:")} <code>{execution.error}</code>{execution.reason ? ` (${execution.reason})` : ''}
          {execution.message ? ` - ${execution.message}` : ''}
          <div className="muted small-mono">{uiText("This request did not reach Revit.")}</div>
        </div>
      )}
      {validationFailed && (
        <div className="execution-banner validation-failed">{uiText("VALIDATION FAILED - Revit ran it, but the model did not change as claimed (")}{validation.validator}).
        </div>
      )}
      {execution.success && (
        <div className="execution-banner ok">{typeof execution.view_name === 'string'
          ? uiText('Activated view: {0}', execution.view_name)
          : <>{uiText("Executed")}{validation ? uiText(" and validated by {0}", validation.validator) : ''}{execution.tool ? ` - ${execution.tool}` : ''}.</>}</div>
      )}
      {toolRefused && (
        <div className="execution-banner refused">{uiText("Refused by the tool in Revit:")} <code>{execution.error ?? 'no reason given'}</code>
          <div className="muted small-mono">{uiText("Nothing was kept: the add-in rolled the run back. The token is spent.")}</div>
        </div>
      )}
      {!execution.success && !refusal && !toolRefused && !validationFailed && (
        <div className="execution-banner failed">{uiText("Failed:")} <code>{execution.error ?? 'error'}</code>
          {execution.message ? ` - ${execution.message}` : ''}
        </div>
      )}

      {showHint && execution.hint && <p className="muted small-mono">{execution.hint}</p>}

      {preconditions.length > 0 && (
        <ul className="spec-errors"><li>{uiText("Preconditions failed:")}</li>{preconditions.map((p, i) => <li key={i}>{p}</li>)}</ul>
      )}

      {validation && (
        <ul className="validation-checks">
          {validation.checks.map((c, i) => (
            <li key={i} className={c.passed === false ? 'check-failed' : 'check-passed'}>
              <span className="check-mark">{c.passed === false ? '✗' : '✓'}</span> {c.detail}
            </li>
          ))}
        </ul>
      )}

      {(execution.evidence_id || (execution.warnings && execution.warnings.length > 0)) && (
        <p className="muted small-mono" style={{ margin: '6px 0 0' }}>
          {execution.evidence_id && <>{uiText("evidence")} <code>{execution.evidence_id}</code></>}
          {execution.warnings && execution.warnings.length > 0 && <> {uiText("| warnings:")} {execution.warnings.join('; ')}</>}
        </p>
      )}

      {execution.result !== undefined && execution.result !== null && (
        <details className="spec-details">
          <summary className="label-text">{uiText("Result from Revit")}</summary>
          <ExecResult result={{ ok: true, data: execution.result }} />
        </details>
      )}
    </div>
  )
}
