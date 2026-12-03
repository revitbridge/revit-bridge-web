import { useEffect, useId, useRef, useState } from 'react'
import { apiFetch, BridgeApiError } from '../../api/client'
import { uiText } from '../../utils/strings'
import { endpoint } from '../connect/modelLibrary'

type ModelList = {
  models: { id: string; created: number | null; owned_by: string | null }[]
  truncated: boolean
}
type Lookup = { list: ModelList } | { hint: string }

function failureHint(error: unknown) {
  if (error instanceof BridgeApiError) {
    if (error.status === 429) return 'Too many model lookups. Try again in a minute.'
    switch (error.body?.reason) {
      case 'unauthorized': return 'The key was not accepted by this endpoint.'
      case 'not_found': return 'This endpoint does not list its models: type the model name.'
      case 'timeout': return 'The endpoint took too long to reply. Try again or type the model name.'
      case 'unreachable': return 'The endpoint could not be reached. Check the URL or type the model name.'
    }
  }
  return "The endpoint's model list could not be read: type the model name."
}

function looksLikeEndpoint(value: string) {
  try {
    const url = new URL(value)
    return /^https?:\/\//i.test(value.trim()) && !!url.hostname && !url.username && !url.password &&
      !url.search && !url.hash && value.trim().length <= 2048
  } catch { return false }
}

type Props = {
  label: string; model: string; baseUrl: string; apiKey: string; entry?: string; auto: boolean
  onChange: (model: string) => void; onSingle: (model: string) => void
}

export default function DiscoverModelField({ label, model, baseUrl, apiKey, entry, auto, onChange, onSingle }: Props) {
  const id = useId()
  const [lookup, setLookup] = useState<Lookup | null>(null)
  const refresh = useRef<(() => void) | null>(null)
  const valid = looksLikeEndpoint(baseUrl)

  useEffect(() => {
    if (!valid) return
    let controller: AbortController | undefined
    let timer: number | undefined
    async function run() {
      window.clearTimeout(timer)
      controller?.abort()
      controller = new AbortController()
      const { signal } = controller
      setLookup({ hint: 'Looking up models...' })
      try {
        const body = entry && !apiKey ? { entry } : { base_url: baseUrl.trim(), ...(apiKey ? { api_key: apiKey } : {}) }
        const list = await apiFetch<ModelList>(endpoint + '/discover', {
          method: 'POST', signal, redirect: 'error', cache: 'no-store', body: JSON.stringify(body),
        })
        if (signal.aborted) return
        setLookup({ list })
        if (list.models.length === 1) onSingle(list.models[0].id)
      } catch (error) {
        if (!signal.aborted) setLookup({ hint: failureHint(error) })
      }
    }
    refresh.current = run
    if (auto) timer = window.setTimeout(run, 600)
    return () => {
      window.clearTimeout(timer)
      controller?.abort()
      refresh.current = null
      setLookup(null)
    }
  }, [baseUrl, apiKey, entry, auto, valid, onSingle])

  const list = lookup && 'list' in lookup ? lookup.list : null
  return <div>
    <label>{label}<input className="input-field" required list={id} aria-describedby={id + '-status'}
      value={model} onChange={e => onChange(e.target.value)} /></label>
    <datalist id={id}>{list?.models.map(({ id, owned_by }) =>
      <option key={id} value={id} label={owned_by ? id + ' - ' + owned_by : id} />)}</datalist>
    <button className="btn-ghost btn-sm" type="button" disabled={!valid} onClick={() => refresh.current?.()}>
      {uiText('Refresh models')}
    </button>
    <div id={id + '-status'} role="status" className="section-copy small">
      {list ? uiText(list.truncated ? '{0} models available, list cut at 500' : '{0} models available', list.models.length)
        : lookup && 'hint' in lookup && uiText(lookup.hint)}
    </div>
  </div>
}
