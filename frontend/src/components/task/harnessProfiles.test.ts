import { expect, it } from 'vitest'
import { parseRuntimeConfig } from '../../config'
import { modeLabel, requestMode } from './chatMode'

it('offers named profiles in host order and shows the default even to a cloud visitor', () => {
  const harness = { profiles: [
    { name: 'measured', base: 'single', roles: [] },
    { name: 'constructor', base: 'roles', roles: [] },
  ], roles: ['analyst', 'planner', 'supervisor', 'optimizer'] }
  const config = (chatModes: string[]) => parseRuntimeConfig(JSON.stringify({
    features: { chatModes, chatModeDefault: 'measured', harness },
  })).features
  const local = config(['auto', 'single', 'roles', 'roles_analyst', 'measured', 'constructor'])
  expect(local.chatModes.slice(-2)).toEqual(['measured', 'constructor'])
  expect(requestMode(local, 'measured')).toBe('measured')
  expect(modeLabel('constructor', null)).toBe('constructor')
  const visitor = config(['auto'])
  expect(modeLabel('auto', visitor.chatModeDefault)).toBe('Auto (measured)')
  expect(requestMode(visitor, 'measured')).toBeUndefined()
})
