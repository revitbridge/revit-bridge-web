import { uiText } from '../../utils/strings'

export const REVIEW_NOTE_TEASER_LENGTH = 120

const labels = {
  pass: 'Reviewer: {0}',
  revise: "Reviewer's reservation: {0}",
  returned: 'The reviewer sent the card back to the planner: {0}',
}

export default function ReviewNote({ kind, text }: { kind: keyof typeof labels; text: string }) {
  const label = uiText(labels[kind], '')
  const className = `card-review is-${kind}`
  const characters = Array.from(text)
  if (characters.length <= REVIEW_NOTE_TEASER_LENGTH && !/[\r\n\u2028\u2029]/.test(text)) {
    return <p className={className} role={kind === 'returned' ? 'status' : undefined}>{label}{text}</p>
  }

  const teaser = characters.slice(0, REVIEW_NOTE_TEASER_LENGTH).join('') + '...'
  return (
    <div className={className}>
      {kind === 'returned' && <p className="sr-only" role="status">{label}{teaser}</p>}
      <details>
        <summary>{label}<span className="review-teaser">{teaser}</span></summary>
        <p>{text}</p>
      </details>
    </div>
  )
}
