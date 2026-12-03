import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react'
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
  onChange: (model: string) => void; onSingle: (model: string) => void; children: ReactNode
}

export default function DiscoverModelField({ label, model, baseUrl, apiKey, entry, auto, onChange, onSingle, children }: Props) {
  const id = useId()
  const [lookup, setLookup] = useState<Lookup | null>(null)
  const controller = useRef<AbortController | null>(null)
  const timer = useRef<number | undefined>(undefined)
  const valid = looksLikeEndpoint(baseUrl)

  const refresh = useCallback(async () => {
    window.clearTimeout(timer.current)
    controller.current?.abort()
    controller.current = new AbortController()
    const { signal } = controller.current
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
  }, [baseUrl, apiKey, entry, onSingle])

  useEffect(() => () => {
    controller.current?.abort()
    setLookup(null)
  }, [refresh])

  useEffect(() => {
    if (auto && valid) timer.current = window.setTimeout(refresh, 600)
    return () => window.clearTimeout(timer.current)
  }, [auto, valid, refresh])

  const list = lookup && 'list' in lookup ? lookup.list : null
  return <>
    <label>{label}<input className="input-field" required list={id} aria-describedby={id + '-status'}
      value={model} onChange={e => onChange(e.target.value)} /></label>
    <datalist id={id}>{list?.models.map(({ id, owned_by }) =>
      <option key={id} value={id} label={owned_by ? id + ' - ' + owned_by : id} />)}</datalist>
    {children}
    <div>
      <button className="btn-ghost btn-sm" type="button" disabled={!valid} onClick={refresh}>
        {uiText('Refresh models')}
      </button>
      <div id={id + '-status'} role="status" className="section-copy small">
        {list ? listStatus(list) : lookup && 'hint' in lookup ? uiText(lookup.hint)
          // A typed key is sent only by an explicit act, never while the address may be half typed.
          : valid && !!apiKey && uiText('Use Refresh models to look up with the key you typed.')}
      </div>
    </div>
  </>
}

function listStatus({ models, truncated }: ModelList) {
  if (truncated) return uiText('{0} models available, list cut at 500', models.length)
  return models.length === 1 ? uiText('1 model available') : uiText('{0} models available', models.length)
}
