import { EXTRA_ROLES } from '../../../config'
import { roleLabel, uiText } from '../../../utils/strings'
import type { StageEvent, ToolEvent, TraceEvent } from '../../../types/hostv2'
import { groupTraceEvents, truncatedArgs, type TraceGroup } from './events'
import './trace.css'

const STAGE_STATE: Record<StageEvent['status'], string> = {
  start: 'in progress',
  end: 'complete',
  interrupted: 'interrupted',
}

function ToolRow({ tool }: { tool: ToolEvent }) {
  const truncated = truncatedArgs(tool.args)
  const args = truncated ? `${truncated.head}...` : JSON.stringify(tool.args)
  const argsTitle = truncated ? uiText("{0} ({1} characters)", args, truncated.chars.toLocaleString('en-US')) : args
  return (
    <li className={`hostv2-trace-tool is-${tool.status}`}>
      <details>
        <summary className="hostv2-trace-summary">
          <span className="hostv2-trace-name">{tool.name}</span>
          <span className="hostv2-trace-args" title={argsTitle}>{args}</span>
          <span className="hostv2-trace-status">
            {tool.status === 'running' && <span className="hostv2-trace-running" aria-hidden="true" />}
            {uiText(tool.status)}
          </span>
          <span className="hostv2-trace-metric">{tool.ms === undefined ? uiText("time unknown") : `${tool.ms} ms`}</span>
          <span className="hostv2-trace-metric">{tool.size === undefined ? uiText("size unknown") : uiText("{0} characters", tool.size.toLocaleString('en-US'))}</span>
        </summary>
        <div className="hostv2-trace-detail">
          {truncated
            ? <>
                <h4>{uiText("Parameters (truncated: the first")} {truncated.head.length.toLocaleString('en-US')} {uiText("of")} {truncated.chars.toLocaleString('en-US')} {uiText("characters)")}</h4>
                <pre tabIndex={0} aria-label={uiText("{0} parameters, truncated", tool.name)}>{truncated.head}</pre>
              </>
            : <>
                <h4>{uiText("Parameters")}</h4>
                <pre tabIndex={0} aria-label={uiText("{0} parameters", tool.name)}>{JSON.stringify(tool.args, null, 2)}</pre>
              </>}
          {tool.preview !== undefined && <>
            <h4>{uiText("Result preview")}</h4>
            <pre tabIndex={0} aria-label={uiText("{0} result preview", tool.name)}>{tool.preview}</pre>
          </>}
        </div>
      </details>
      {tool.status === 'error' && <p className="hostv2-trace-error">{tool.error || 'Tool failed without an error message.'}</p>}
      {tool.status === 'interrupted' && <p className="hostv2-trace-interrupted">{uiText("The turn ended before this call reported back.")}</p>}
    </li>
  )
}

function StageGroup({ group, level = 3 }: { group: TraceGroup; level?: number }) {
  const stage = group.stage
  const Heading = `h${Math.min(level, 6)}` as 'h3' | 'h4' | 'h5' | 'h6'
  return <div className="hostv2-trace-group">
    {stage && <Heading className="hostv2-trace-stage" aria-level={level > 6 ? level : undefined}>
      <span data-role={EXTRA_ROLES.find(role => role === stage.role)}>{roleLabel(stage.role)}</span>
      <span className="hostv2-trace-model">{stage.model}</span>
      <span className={`hostv2-trace-stage-state is-${stage.status}`}>{uiText(STAGE_STATE[stage.status])}</span>
    </Heading>}
    {group.items.length > 0 && <ol className="hostv2-trace-tools">
      {group.items.map((item, i) => item.type === 'tool'
        ? <ToolRow key={'tool-' + item.id} tool={item} />
        : <li className="hostv2-nested-stage" key={i}><StageGroup group={item} level={level + 1} /></li>)}
    </ol>}
  </div>
}

export function TraceTimeline({ events }: { events: TraceEvent[] }) {
  const groups = groupTraceEvents(events).filter(group => !group.nested)
  if (groups.length === 0) return null
  return (
    <section className="hostv2-trace" aria-label={uiText("Tool activity")}>
      {groups.map((group, index) => <StageGroup key={index} group={group} />)}
    </section>
  )
}

export default TraceTimeline
