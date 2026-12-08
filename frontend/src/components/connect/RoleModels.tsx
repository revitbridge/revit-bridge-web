import { uiText } from '../../utils/strings'
import type { RoleModels as Models } from '../../config'
import { MODELS_FROM_ENV, MODELS_FROM_FILE, roleRows } from './models'

interface Props {
  models: Models
  modelsFile: boolean
}

export default function RoleModels({ models, modelsFile }: Props) {
  return (
    <section className="card section">
      <h3 className="heading-display section-title">{uiText("Models by role")}</h3>
      <p className="section-copy">{uiText(modelsFile ? MODELS_FROM_FILE : MODELS_FROM_ENV)}</p>
      <div className="table-scroll">
        <table className="evidence-table role-models">
          <thead><tr><th>{uiText("Role")}</th><th>{uiText("Model")}</th></tr></thead>
          <tbody>
            {roleRows(models).map(row => (
              <tr key={row.role} data-role={row.role}>
                <td>{uiText(row.label)} <span className="section-copy small">({uiText(row.does)})</span></td>
                <td className="mono">{row.model === 'not set' ? uiText('not set') : row.model}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}
