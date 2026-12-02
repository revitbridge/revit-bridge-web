import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { parseSseFrame } from '../../api/chat'
import Capture from './Capture'

afterEach(() => vi.unstubAllGlobals())

it.each([['en', 'Described for the planner'], ['zh', '已转述给规划员']])(
  'shows described capture delivery in %s', (language, label) => {
    vi.stubGlobal('navigator', { languages: [language] })
    const event = parseSseFrame('event: capture_context\ndata: {"states":{"plan":"described"}}')
    expect(event?.type).toBe('capture_context')
    if (event?.type !== 'capture_context') throw new Error('Missing capture states')
    const image = { capture_id: 'plan', png_base64: '', width: 1, height: 1, view_name: 'Plan',
      context_reason: event.states.plan }
    expect(renderToStaticMarkup(<Capture image={image} hidden={false} older={false} expired={false}
      toggle={() => {}} />)).toContain(label)
  })
