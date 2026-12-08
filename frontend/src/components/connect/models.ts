/* The rows of the Connect page's "Models by role": each role's model name as the host
   announces it (features.models), and the line saying where the names come from. */

import { ROLES, type RoleModels, type RoleName } from '../../config'

const ROLE_LABELS: Record<RoleName, { label: string; does: string }> = {
  looker: { label: 'Looker', does: 'describes images' },
  planner: { label: 'Planner', does: 'picks the tool and fills it in (the chat)' },
}

export const MODELS_FROM_FILE = "Host models use the configured role mappings."
export const MODELS_FROM_ENV = "Host models can be configured in Settings."
export interface RoleRow {
  role: RoleName
  label: string
  does: string
  model: string        // the name, or 'not set'
}

export function roleRows(models: RoleModels): RoleRow[] {
  return ROLES.map(role => ({ role, ...ROLE_LABELS[role], model: models[role] ?? 'not set' }))
}
