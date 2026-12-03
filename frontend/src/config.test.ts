import { describe, expect, it, vi } from 'vitest'
import { loadRuntimeConfig, parseRuntimeConfig } from './config'

describe('the model library config', () => {
  const roles = { planner: 'Sketch', supervisor: null, analyst: null, optimizer: null }
  const entry = { name: 'Sketch', model: 'picture', source: 'file', vision: true }
  it('reads harness model names and selections independently, leaving absent keys absent', () => {
    const harness = { roles: ['reviewer', 'scout', 'looker'], profiles: [
      { name: 'reviewed', base: 'roles_analyst', roles: ['reviewer'] },
    ] }
    const cfg = parseRuntimeConfig(JSON.stringify({ features: { harness, models: { reviewer: 'repair', scout: 42 },
      modelSelection: { reviewer: 'Invalid name', looker: 'Vision' } } }))
    expect(cfg.features.models).toEqual({ analyst: null, planner: null, supervisor: null, reviewer: 'repair', scout: null })
    expect(cfg.features.modelSelection).toEqual({ ...roles, planner: null, reviewer: null, looker: 'Vision' })
  })
  it('reads only public entry fields and the four role selections', () => {
    const cfg = parseRuntimeConfig(JSON.stringify({ features: {
      modelLibrary: [{ ...entry, base_url: 'https://private.example' }], modelSelection: roles,
      models: { planner: 'picture', optimizer: 'picture' },
    } }))
    expect(cfg.features.modelLibrary).toEqual([entry])
    expect(cfg.features.modelSelection).toEqual(roles)
    expect(cfg.features.models.optimizer).toBe('picture')
  })
  it('uses an empty library and null selections on an older host or malformed input', () => {
    for (const features of [{}, { modelLibrary: {}, modelSelection: 'Sketch' }]) {
      const cfg = parseRuntimeConfig(JSON.stringify({ features }))
      expect(cfg.features.modelLibrary).toEqual([])
      expect(cfg.features.modelSelection).toEqual({ ...roles, planner: null })
    }
    const cfg = parseRuntimeConfig(JSON.stringify({ features: {
      modelLibrary: [null, { ...entry, source: 'local' }, { ...entry, vision: 'true' },
        { ...entry, source: 'saved', name: '3invalid' }, entry, entry],
      modelSelection: { planner: 3, analyst: '', supervisor: 'invalid name', optimizer: 'Sketch' },
    } }))
    expect(cfg.features.modelLibrary).toEqual([entry])
    expect(cfg.features.modelSelection).toEqual({ ...roles, planner: null, optimizer: 'Sketch' })
  })
})

const NO_MODELS = {
  models: { analyst: null, planner: null, supervisor: null }, modelsFile: false, roles: false,
  modelLibrary: [], modelSelection: { analyst: null, planner: null, supervisor: null, optimizer: null },
  chatModes: [], chatModeDefault: null, runModes: ['confirm'], authoring: false,
}

describe('parseRuntimeConfig', () => {
  it('reads live model policy from the API of a split deployment before rendering', async () => {
    const apiBase = 'https://split.example'
    const fetch = vi.fn(async (url: string) => Response.json(url === '/config.json'
      ? { apiBase, features: { serverModel: false, byoModel: true } }
      : { features: { serverModel: true, byoModel: false, models: { planner: 'server-model' } } }))
    vi.stubGlobal('fetch', fetch)
    try {
      const cfg = await loadRuntimeConfig()
      expect(cfg.apiBase).toBe(apiBase)
      expect(cfg.features).toMatchObject({ serverModel: true, byoModel: false, models: { planner: 'server-model' } })
      expect(fetch.mock.calls.map(([url]) => url)).toEqual(['/config.json', apiBase + '/config.json'])
    } finally { vi.unstubAllGlobals() }
  })

  it('uses the API host’s profiles on a split deployment and preserves legacy mode choices', async () => {
    const harness = { roles: ['scout'], profiles: [{ name: 'survey', base: 'roles_analyst', roles: ['scout'] }] }
    const modes = { chatModes: ['auto', 'survey'], chatModeDefault: 'survey' }
    const shell = { apiBase: 'https://split.example', features: { chatModes: ['auto', 'single'], chatModeDefault: 'single' } }
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    try {
      fetch.mockResolvedValueOnce(Response.json(shell)).mockResolvedValueOnce(Response.json({ features: {
        harness, ...modes, models: { scout: 'survey-model' }, modelSelection: { scout: 'Survey' },
      } }))
      expect((await loadRuntimeConfig()).features).toMatchObject({
        harness, ...modes, models: { scout: 'survey-model' }, modelSelection: { scout: 'Survey' },
      })
      fetch.mockResolvedValueOnce(Response.json(shell)).mockResolvedValueOnce(Response.json({ features: {} }))
      expect((await loadRuntimeConfig()).features).toMatchObject(shell.features)
    } finally { vi.unstubAllGlobals() }
  })

  it('reads apiBase / wsBase / features and strips trailing slashes', () => {
    const cfg = parseRuntimeConfig(JSON.stringify({
      apiBase: 'https://api.example.com/',
      wsBase: 'wss://api.example.com/api/v1/bridge/ws/',
      features: { admin: true, maxDevices: 3 },
    }), 'application/json')
    expect(cfg.apiBase).toBe('https://api.example.com')
    expect(cfg.wsBase).toBe('wss://api.example.com/api/v1/bridge/ws')
    expect(cfg.features).toEqual({ mode: 'cloud', byoModel: true, serverModel: false, admin: true, maxDevices: 3, ...NO_MODELS })
  })

  it('requires a live API report before treating a split host as configured', async () => {
    vi.stubGlobal('fetch', async (url: string) => url === '/config.json'
      ? Response.json({ apiBase: 'https://split.example', features: { serverModel: true, byoModel: false } })
      : new Response(null, { status: 503 }))
    try {
      const cfg = await loadRuntimeConfig()
      expect(cfg.features.serverModel).toBe(false)
      expect(cfg.features.byoModel).toBe(false)
      expect(parseRuntimeConfig('{"features":{"serverModel":"false"}}').features.serverModel).toBe(false)
    } finally { vi.unstubAllGlobals() }
  })

  it('reads the deploy mode; a config that does not say local is a cloud host, as before modes', () => {
    const local = parseRuntimeConfig(JSON.stringify({ features: { mode: 'local', admin: false, maxDevices: 0 } }))
    expect(local.features).toEqual({ mode: 'local', byoModel: true, serverModel: false, admin: false, maxDevices: 0, ...NO_MODELS })
    expect(parseRuntimeConfig(JSON.stringify({ features: { mode: 'cloud' } })).features.mode).toBe('cloud')
    expect(parseRuntimeConfig(JSON.stringify({ features: { mode: 'remote' } })).features.mode).toBe('cloud')
    expect(parseRuntimeConfig(JSON.stringify({ features: {} })).features.mode).toBe('cloud')
    expect(parseRuntimeConfig('{}').features.mode).toBe('cloud')
  })

  it('reads the model name of each role and where the names come from; anything else is no name', () => {
    const file = parseRuntimeConfig(JSON.stringify({ features: {
      models: { analyst: 'small-model', planner: 'main-model', supervisor: 'small-model' }, modelsFile: true } }))
    expect(file.features.models).toEqual({ analyst: 'small-model', planner: 'main-model', supervisor: 'small-model' })
    expect(file.features.modelsFile).toBe(true)
    const odd = parseRuntimeConfig(JSON.stringify({ features: {
      models: { analyst: 7, planner: '', supervisor: null, reviewer: 'x' }, modelsFile: 'yes' } }))
    expect(odd.features.models).toEqual({ analyst: null, planner: null, supervisor: null })
    expect(odd.features.modelsFile).toBe(false)
    expect(parseRuntimeConfig(JSON.stringify({ features: { models: 'main' } })).features.models)
      .toEqual({ analyst: null, planner: null, supervisor: null })
    // An older host without the fields: no names, not from a file, no roles.
    expect(parseRuntimeConfig('{}').features).toMatchObject(NO_MODELS)
  })

  it('reads whether the chat runs in roles: only true is true (an older host ran one loop)', () => {
    expect(parseRuntimeConfig(JSON.stringify({ features: { roles: true } })).features.roles).toBe(true)
    expect(parseRuntimeConfig(JSON.stringify({ features: { roles: false } })).features.roles).toBe(false)
    expect(parseRuntimeConfig(JSON.stringify({ features: { roles: 'yes' } })).features.roles).toBe(false)
    expect(parseRuntimeConfig('{}').features.roles).toBe(false)
  })

  it('reads the chat modes the host offers and what auto runs; anything else is none', () => {
    const local = parseRuntimeConfig(JSON.stringify({ features: {
      chatModes: ['auto', 'single', 'roles', 'roles_analyst'], chatModeDefault: 'roles' } }))
    expect(local.features.chatModes).toEqual(['auto', 'single', 'roles', 'roles_analyst'])
    expect(local.features.chatModeDefault).toBe('roles')
    const odd = parseRuntimeConfig(JSON.stringify({ features: {
      chatModes: ['auto', 'fast', 7, 'roles', 'roles'], chatModeDefault: 'auto' } }))
    expect(odd.features.chatModes).toEqual(['auto', 'roles'])
    expect(odd.features.chatModeDefault).toBeNull()                    // auto is never what auto runs
    expect(parseRuntimeConfig(JSON.stringify({ features: { chatModes: 'roles' } })).features.chatModes).toEqual([])
    expect(parseRuntimeConfig('{}').features).toMatchObject({ chatModes: [], chatModeDefault: null })
  })

  it('accepts the static config.example.json shape a split deployment ships', async () => {
    const example = await import('../public/config.example.json')
    const cfg = parseRuntimeConfig(JSON.stringify(example.default))
    expect(cfg.apiBase).toBe('https://api.example.com')
    expect(cfg.features.maxDevices).toBe(20)
    expect(cfg.features.mode).toBe('cloud')          // a split deployment is a cloud host
  })

  it('refuses the SPA fallback page a static host returns instead of the file', () => {
    expect(() => parseRuntimeConfig('<!doctype html><html></html>', 'text/html')).toThrow(/not JSON/)
    expect(() => parseRuntimeConfig('{"apiBase": ""}', 'text/html; charset=utf-8')).toThrow(/not JSON/)
  })
})
