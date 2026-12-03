// @vitest-environment jsdom
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { chatEvents } from '../../../api/chat'
import type { TraceEvent } from '../../../types/hostv2'
import { createTaskFlow, usageOf } from '../../task/flow'
import TokenPanel from './TokenPanel'
import TraceTimeline from './TraceTimeline'

// Trace frames recorded from /api/chat using the repository's scripted model and fake add-in.
const streams = {
  single: [
    { type: 'stage', role: 'planner', model: 'fake-1', status: 'start', mode: 'single' },
    { type: 'usage', role: 'planner', model: 'fake-1', round: 1, input: 1000, output: 50, cache_read: 800, cache_write: null, ms: 0 },
    { type: 'tool', id: '1.1.1', role: 'planner', name: 'query', args: { kind: 'levels' }, status: 'running' },
    { type: 'tool', id: '1.1.1', role: 'planner', name: 'query', args: { kind: 'levels' }, status: 'ok', ms: 0, size: 124, preview: '{"kind": "levels", "items": [{"id": 1, "name": "L1", "elevation_mm": 0.0}, {"id": 2, "name": "L2", "elevation_mm": 3500.0}]}' },
    { type: 'usage', role: 'planner', model: 'fake-1', round: 2, input: 2006, output: 300, cache_read: 1920, cache_write: null, ms: 16 },
    { type: 'stage', role: 'planner', model: 'fake-1', status: 'end' },
  ],
  changed: [
    { type: 'stage', role: 'planner', model: 'changed-model', status: 'start', mode: 'single' },
    { type: 'usage', role: 'planner', model: 'changed-model', round: 1, input: 12000, output: 80, cache_read: 4000, cache_write: 7000, ms: 0 },
    { type: 'stage', role: 'planner', model: 'changed-model', status: 'end' },
  ],
  planner: [
    { type: 'stage', role: 'planner', model: 'fake-1', status: 'start', mode: 'roles' },
    { type: 'usage', role: 'planner', model: 'fake-1', round: 1, input: 2006, output: 300, cache_read: 1920, cache_write: null, ms: 0 },
    { type: 'stage', role: 'planner', model: 'fake-1', status: 'end' },
  ],
  supervisor: [
    { type: 'stage', role: 'supervisor', model: 'fake-1', status: 'start', mode: 'roles' },
    { type: 'usage', role: 'supervisor', model: 'fake-1', round: 1, input: 1000, output: 50, cache_read: 800, cache_write: null, ms: 0 },
    { type: 'stage', role: 'supervisor', model: 'fake-1', status: 'end' },
  ],
  retry: [
    { type: 'stage', role: 'supervisor', model: 'fake-1', status: 'start', mode: 'roles' },
    { type: 'usage', role: 'supervisor', model: 'fake-1', round: 1, input: 12000, output: 80, cache_read: 4000, cache_write: 7000, ms: 0 },
    { type: 'stage', role: 'supervisor', model: 'fake-1', status: 'end' },
    { type: 'stage', role: 'planner', model: 'fake-1', status: 'start' },
    { type: 'usage', role: 'planner', model: 'fake-1', round: 2, input: 2006, output: 300, cache_read: 1920, cache_write: null, ms: 0 },
    { type: 'stage', role: 'planner', model: 'fake-1', status: 'end' },
  ],
  analyst: [
    { type: 'stage', role: 'analyst', model: 'fake-1', status: 'start', mode: 'roles_analyst' },
    { type: 'usage', role: 'analyst', model: 'fake-1', round: 1, input: 12000, output: 80, cache_read: 4000, cache_write: 7000, ms: 0 },
    { type: 'stage', role: 'analyst', model: 'fake-1', status: 'end' },
    { type: 'stage', role: 'planner', model: 'fake-1', status: 'start' },
    { type: 'usage', role: 'planner', model: 'fake-1', round: 2, input: 1000, output: 50, cache_read: 800, cache_write: null, ms: 0 },
    { type: 'stage', role: 'planner', model: 'fake-1', status: 'end' },
  ],
  analystReport: [
    { type: 'stage', role: 'supervisor', model: 'fake-1', status: 'start', mode: 'roles_analyst' },
    { type: 'usage', role: 'supervisor', model: 'fake-1', round: 1, input: 758, output: 967, cache_read: null, cache_write: null, ms: 0 },
    { type: 'stage', role: 'supervisor', model: 'fake-1', status: 'end' },
  ],
} satisfies Record<string, (TraceEvent & { mode?: string })[]>

// Built-in roles can change models between turns or make a repair call within a stage.
const modelChanges = {
  plannerA: [
    { type: 'stage', role: 'planner', model: 'plan-a', status: 'start', mode: 'roles' },
    { type: 'usage', role: 'planner', model: 'plan-a', round: 1, input: 100, output: 10, cache_read: 10, cache_write: null, ms: 0 },
    { type: 'stage', role: 'planner', model: 'plan-a', status: 'end' },
  ],
  supervisorThenPlannerB: [
    ...streams.supervisor,
    { type: 'stage', role: 'planner', model: 'plan-b', status: 'start' },
    { type: 'usage', role: 'planner', model: 'plan-b', round: 2, input: 200, output: 20, cache_read: 0, cache_write: null, ms: 0 },
    { type: 'stage', role: 'planner', model: 'plan-b', status: 'end' },
  ],
  supervisorRepair: [
    { type: 'stage', role: 'supervisor', model: 'supervisor-a', status: 'start', mode: 'roles' },
    { type: 'usage', role: 'supervisor', model: 'supervisor-a', round: 1, input: 80, output: 12, cache_read: 20, cache_write: null, ms: 0 },
    { type: 'usage', role: 'supervisor', model: 'repair', round: 2, input: 40, output: 6, cache_read: 10, cache_write: null, ms: 0 },
    { type: 'stage', role: 'supervisor', model: 'supervisor-a', status: 'end' },
  ],
} satisfies Record<string, (TraceEvent & { mode?: string })[]>

// Exact DOM text from rendering the same recordings with origin/main (174fea6).
const countsHeader = 'Input | Cache read | Hit rate | Cache write | Output | Calls'
const rolesHeader = 'Role | Input | Cache read | Hit rate | Cache write | Output | Calls'
const completedQuery = 'query{"kind":"levels"}ok0 ms124 charactersParameters{\n  "kind": "levels"\n}Result preview{"kind": "levels", "items": [{"id": 1, "name": "L1", "elevation_mm": 0.0}, {"id": 2, "name": "L2", "elevation_mm": 3500.0}]}'

const cases = [
  {
    name: 'single', turns: [streams.single],
    timeline: [
      [
        'plannerfake-1complete',
        completedQuery,
      ],
    ],
    summary: 'TokensThis turn: 3,006 in / 350 out (2 calls) | Session: 3,006 in / 350 out (2 calls)',
    turnRows: [
      countsHeader,
      '3,006 | 2,720 | 90.5% | - | 350 | 2',
    ],
  },
  {
    name: 'roles, planner then supervisor', turns: [streams.planner, streams.supervisor],
    timeline: [
      ['plannerfake-1complete'],
      ['supervisorfake-1complete'],
    ],
    summary: 'TokensThis turn: 1,000 in / 50 out (1 calls) | Session: 3,006 in / 350 out (2 calls)',
    turnRows: [
      rolesHeader,
      'supervisor | 1,000 | 800 | 80.0% | - | 50 | 1',
      'Total | 1,000 | 800 | 80.0% | - | 50 | 1',
    ],
    sessionRows: [
      rolesHeader,
      'planner | 2,006 | 1,920 | 95.7% | - | 300 | 1',
      'supervisor | 1,000 | 800 | 80.0% | - | 50 | 1',
      'Total | 3,006 | 2,720 | 90.5% | - | 350 | 2',
    ],
  },
  {
    name: 'roles, supervisor first on retry', turns: [streams.retry],
    timeline: [
      [
        'supervisorfake-1complete',
        'plannerfake-1complete',
      ],
    ],
    summary: 'TokensThis turn: 14,006 in / 380 out (2 calls) | Session: 14,006 in / 380 out (2 calls)',
    turnRows: [
      rolesHeader,
      'planner | 2,006 | 1,920 | 95.7% | - | 300 | 1',
      'supervisor | 12,000 | 4,000 | 33.3% | 7,000 | 80 | 1',
      'Total | 14,006 | 5,920 | 42.3% | - | 380 | 2',
    ],
  },
  {
    name: 'roles_analyst', turns: [streams.analyst, streams.analystReport],
    timeline: [
      [
        'analystfake-1complete',
        'plannerfake-1complete',
      ],
      ['supervisorfake-1complete'],
    ],
    summary: 'TokensThis turn: 758 in / 967 out (1 calls) | Session: 13,758 in / 1,097 out (3 calls)',
    turnRows: [
      rolesHeader,
      'supervisor | 758 | - | - | - | 967 | 1',
      'Total | 758 | - | - | - | 967 | 1',
    ],
    sessionRows: [
      rolesHeader,
      'analyst | 12,000 | 4,000 | 33.3% | 7,000 | 80 | 1',
      'planner | 1,000 | 800 | 80.0% | - | 50 | 1',
      'supervisor | 758 | - | - | - | 967 | 1',
      'Total | 13,758 | - | - | - | 1,097 | 3',
    ],
  },
  {
    name: 'single, stream breaks during query', turns: [streams.single.slice(0, 3)], broken: true,
    timeline: [
      [
        'plannerfake-1interrupted',
        'query{"kind":"levels"}interruptedtime unknownsize unknownParameters{\n  "kind": "levels"\n}The turn ended before this call reported back.',
      ],
    ],
    summary: 'TokensThis turn: 1,000 in / 50 out (1 calls) | Session: 1,000 in / 50 out (1 calls)',
    turnRows: [
      countsHeader,
      '1,000 | 800 | 80.0% | - | 50 | 1',
    ],
  },
  {
    name: 'single, model changes between turns', turns: [streams.single, streams.changed],
    timeline: [
      [
        'plannerfake-1complete',
        completedQuery,
      ],
      ['plannerchanged-modelcomplete'],
    ],
    summary: 'TokensThis turn: 12,000 in / 80 out (1 calls) | Session: 15,006 in / 430 out (3 calls)',
    turnRows: [
      countsHeader,
      '12,000 | 4,000 | 33.3% | 7,000 | 80 | 1',
    ],
    sessionRows: [
      countsHeader,
      '15,006 | 6,720 | 44.8% | - | 430 | 3',
    ],
  },
  {
    name: 'roles, planner changes models across turns', turns: [modelChanges.plannerA, modelChanges.supervisorThenPlannerB],
    timeline: [
      ['plannerplan-acomplete'],
      ['supervisorfake-1complete', 'plannerplan-bcomplete'],
    ],
    summary: 'TokensThis turn: 1,200 in / 70 out (2 calls) | Session: 1,300 in / 80 out (3 calls)',
    turnRows: [
      rolesHeader,
      'planner | 200 | 0 | 0.0% | - | 20 | 1',
      'supervisor | 1,000 | 800 | 80.0% | - | 50 | 1',
      'Total | 1,200 | 800 | 66.7% | - | 70 | 2',
    ],
    sessionRows: [
      rolesHeader,
      'planner | 300 | 10 | 3.3% | - | 30 | 2',
      'supervisor | 1,000 | 800 | 80.0% | - | 50 | 1',
      'Total | 1,300 | 810 | 62.3% | - | 80 | 3',
    ],
  },
  {
    name: 'roles, supervisor uses a second model for repair', turns: [modelChanges.supervisorRepair],
    timeline: [['supervisorsupervisor-acomplete']],
    summary: 'TokensThis turn: 120 in / 18 out (2 calls) | Session: 120 in / 18 out (2 calls)',
    turnRows: [
      rolesHeader,
      'supervisor | 120 | 30 | 25.0% | - | 18 | 2',
      'Total | 120 | 30 | 25.0% | - | 18 | 2',
    ],
  },
]

afterEach(() => vi.unstubAllGlobals())

it.each(cases)('matches main row by row for $name', async ({ turns, broken, timeline, summary, turnRows, sessionRows }) => {
  const fetch = vi.fn()
  vi.stubGlobal('fetch', fetch)
  const flow = createTaskFlow({ events: chatEvents, api: { confirm: vi.fn(), reconcile: vi.fn(), runTool: vi.fn() } })
  for (const frames of turns) {
    const sse = frames.map(({ type, ...data }) => `event: ${type}\ndata: ${JSON.stringify(data)}\n\n`).join('')
    fetch.mockResolvedValueOnce(new Response(sse + (broken ? '' : 'event: done\ndata: [DONE]\n\n')))
    await flow.send('replay')
  }

  const { bridge } = flow.store.getState()
  const view = document.createElement('div')
  view.innerHTML = renderToStaticMarkup(<>
    {bridge.messages.map((reply, i) => reply.trace && <TraceTimeline key={i} events={reply.trace} />)}
    <TokenPanel {...usageOf(bridge)} />
  </>)
  const timelines = Array.from(view.querySelectorAll('.hostv2-trace'), trace =>
    Array.from(trace.children).flatMap(group => Array.from(group.children).flatMap(row =>
      row.tagName === 'OL' ? Array.from(row.children, item => item.textContent) : [row.textContent])))
  expect(timelines).toEqual(timeline)
  expect(view.querySelector('.hostv2-tokens > summary')?.textContent).toBe(summary)

  const columns = Array.from(view.querySelectorAll('.hostv2-token-column'))
  expect(columns.map(column => column.querySelector('h3')?.textContent)).toEqual(['This turn', 'This session'])
  expect(columns.map(column => column.querySelector('caption')?.textContent)).toEqual(['This turn token usage', 'This session token usage'])
  expect(columns.map(column => Array.from(column.querySelectorAll('tr'), row =>
    Array.from(row.cells, cell => cell.textContent).join(' | ')))).toEqual([turnRows, sessionRows ?? turnRows])
})
