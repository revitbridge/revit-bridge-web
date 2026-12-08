import { useEffect, useRef, useState } from 'react'
import { apiFetch } from '../../api/client'
import { deviceHeaders } from '../../store'
import { uiText } from '../../utils/strings'
import { getErrorMessage } from '../../utils/errors'
import type { Mention, MentionCandidates } from '../../types/hostv2'
import { elementId } from '../hostv2/mention/controller'
import { hasLineBreak } from '../hostv2/mention/model'

/* Older add-ins offer an explicit read of the designer's current selection. */
export default function SelectionWatch({ disabled, onPick }: { disabled?: boolean; onPick: (items: Mention[]) => void }) {
  const active = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  useEffect(() => () => active.current?.abort(), [])
  async function takeSelection() {
    if (disabled || active.current) return
    const controller = new AbortController()
    active.current = controller
    setBusy(true)
    setNotice('')
    try {
      const reply = await apiFetch<MentionCandidates>('/api/v1/bridge/mentions?kind=element&source=selection', {
        signal: controller.signal, headers: deviceHeaders(),
      })
      if (controller.signal.aborted) return
      const items: Mention[] = []
      for (const row of reply.items) {
        const id = elementId(row)
        if (row.kind === 'element' && id && row.document_id && !row.disabled && !hasLineBreak(row.name ?? ''))
          items.push({ kind: 'element', id, name: row.name ?? '', document_id: row.document_id })
      }
      if (reply.truncated) setNotice(uiText("Narrow the selection and try again."))
      else if (!items.length) setNotice(uiText("No matching elements selected."))
      else onPick(items)
    } catch (error) {
      if (!controller.signal.aborted) setNotice(getErrorMessage(error))
    } finally {
      active.current = null
      setBusy(false)
    }
  }
  return <div className="selection-watch">
    <button type="button" disabled={disabled || busy} onClick={() => void takeSelection()}>{uiText("Take current selection")}</button>
    {notice && <p role="status">{notice}</p>}
  </div>
}
