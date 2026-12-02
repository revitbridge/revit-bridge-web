import { EXTRA_ROLES } from '../../../config'
import type { Role, StageEvent, ToolEvent, TraceEvent, UsageEvent } from '../../../types/hostv2'

/** The latest event wins; a tool keeps its first position in the timeline. */
export function mergeToolEvents(events: readonly TraceEvent[]): ToolEvent[] {
  const tools = new Map<string, ToolEvent>()
  for (const event of events) {
    if (event.type === 'tool') tools.set(event.id, { ...event })
  }
  return [...tools.values()]
}

/** In opening order, so closing the inner stage exposes its enclosing stage again. */
export function openStages(events: readonly TraceEvent[]): StageEvent[] {
  const open = new Map<Role, StageEvent>()
  for (const event of events) {
    if (event.type !== 'stage') continue
    open.delete(event.role)
    if (event.status === 'start') open.set(event.role, event)
  }
  return [...open.values()]
}

export function replyRole(events: readonly TraceEvent[] = []): Role {
  return openStages(events).at(-1)?.role ?? events.findLast(e => e.type === 'stage')?.role ?? 'planner'
}

/** The events of a turn whose stream has ended, with what was still open closed as
    interrupted: one 'interrupted' event per tool whose latest event is 'running', and one
    per stage started and never ended. The same array when nothing was open. */
export function interruptOpen(events: readonly TraceEvent[]): TraceEvent[] {
  const extra: TraceEvent[] = []
  for (const tool of mergeToolEvents(events)) {
    if (tool.status === 'running') extra.push({ ...tool, status: 'interrupted' })
  }
  for (const stage of openStages(events).reverse()) {
    extra.push({ ...stage, status: 'interrupted' })
  }
  return extra.length > 0 ? [...events, ...extra] : events as TraceEvent[]
}

export interface TruncatedArgs {
  chars: number
  head: string
}

/** The truncation marker the server sends instead of long arguments, or null. */
export function truncatedArgs(args: Record<string, unknown>): TruncatedArgs | null {
  if (args._truncated !== true || typeof args._chars !== 'number' || typeof args._head !== 'string') return null
  return { chars: args._chars, head: args._head }
}

export interface TraceGroup {
  type: 'group'
  stage?: StageEvent
  nested: boolean
  items: (TraceGroup | ToolEvent)[]
  readonly tools: ToolEvent[]
}

function traceGroup(stage?: StageEvent, parent?: TraceGroup): TraceGroup {
  const group: TraceGroup = {
    type: 'group', stage, nested: !!parent, items: [],
    get tools() { return this.items.filter(item => item.type === 'tool') },
  }
  parent?.items.push(group)
  return group
}

/** A completion belongs to the stage in which its tool started. A tool goes to the open
    stage of its own role; when its role has none, to the stage opened last that is still
    open (the one enclosing it), so a role that differs from the stage's never detaches
    the row; with no open stage at all it is ungrouped. */
export function groupTraceEvents(events: readonly TraceEvent[]): TraceGroup[] {
  const tools = new Map(mergeToolEvents(events).map(event => [event.id, event]))
  const seen = new Set<string>()
  const active = new Map<Role, TraceGroup>()
  const groups: TraceGroup[] = []
  let ungrouped: TraceGroup | undefined
  for (const event of events) {
    if (event.type === 'stage') {
      const current = active.get(event.role)
      if (event.status !== 'start' && current) {           // end, or interrupted
        current.stage = { ...event }
        active.delete(event.role)
      } else {
        const parent = [...active.values()].at(-1)
        // Overlapping built-in stages have always been sibling groups.
        const nested = EXTRA_ROLES.some(role => role === event.role || role === parent?.stage?.role)
        const group = traceGroup(event, nested ? parent : undefined)
        groups.push(group)
        if (event.status === 'start') {
          active.delete(event.role)          // re-insert: the Map's order is the opening order
          active.set(event.role, group)
        }
      }
      ungrouped = undefined
    } else if (event.type === 'tool' && !seen.has(event.id)) {
      let group = active.get(event.role) ?? [...active.values()].at(-1)
      if (!group) {
        if (!ungrouped) {
          ungrouped = traceGroup()
          groups.push(ungrouped)
        }
        group = ungrouped
      }
      group.items.push(tools.get(event.id)!)
      seen.add(event.id)
    }
  }
  return groups
}

type TokenField = 'input' | 'output' | 'cache_read' | 'cache_write'

export interface UsageTotal {
  input: number | null
  output: number | null
  cache_read: number | null
  cache_write: number | null
  ms: number
  calls: number
  cache_hit_rate: number | null
}

const isCount = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value)

/** Unknown values propagate independently through each token column: a value that is not
    a number - null, or a field missing altogether - makes that column's total unknown. */
export function sumUsage(events: readonly UsageEvent[]): UsageTotal {
  const sum = (field: TokenField): number | null => {
    let total = 0
    for (const event of events) {
      const value: unknown = event[field]
      if (!isCount(value)) return null
      total += value
    }
    return total
  }
  const input = sum('input')
  const cacheRead = sum('cache_read')
  return {
    input,
    output: sum('output'),
    cache_read: cacheRead,
    cache_write: sum('cache_write'),
    ms: events.reduce((total, event) => total + (isCount(event.ms) ? event.ms : 0), 0),
    calls: events.length,
    cache_hit_rate: input === null || input === 0 || cacheRead === null ? null : cacheRead / input,
  }
}
