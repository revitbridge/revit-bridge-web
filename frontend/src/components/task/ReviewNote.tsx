export default function ReviewNote({ kind, text }: { kind: 'pass' | 'revise' | 'returned'; text: string }) {
  return (
    <div className={`card-review is-${kind}`} role={kind === 'returned' ? 'status' : undefined}>
      <details>
        <summary title={text}>{text.split(/\r\n?|\n/, 1)[0]}</summary>
        <p>{text}</p>
      </details>
    </div>
  )
}
