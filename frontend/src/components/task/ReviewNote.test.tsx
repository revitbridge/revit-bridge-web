// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import ReviewNote, { REVIEW_NOTE_TEASER_LENGTH } from './ReviewNote'

const prefix = 'The reviewer sent the card back to the planner: '

function renderReturned(text: string) {
  const bubble = document.createElement('div')
  bubble.className = 'chat-bubble'
  bubble.innerHTML = renderToStaticMarkup(<ReviewNote kind="returned" text={text} />)
  return bubble
}

it('renders a single status paragraph through the 120-character boundary', () => {
  const text = '🔎'.repeat(120)
  const bubble = renderReturned(text)
  expect(REVIEW_NOTE_TEASER_LENGTH).toBe(120)
  expect(bubble.querySelector('p[role="status"]')?.textContent).toBe(prefix + text)
  expect(bubble.textContent).toBe(prefix + text)
  expect(bubble.querySelector('details, [title]')).toBeNull()
})

it.each([
  ['over-length', '🔎'.repeat(120) + 'x', '🔎'.repeat(120)],
  ['multiline', 'Check the level.\nCheck the height.', 'Check the level.\nCheck the height.'],
])('keeps the %s send-back announcement stable while the full note is open', (_, text, head) => {
  const bubble = renderReturned(text)
  const status = bubble.querySelector('[role="status"]')!
  const details = bubble.querySelector('details')!
  const summary = details.querySelector('summary')!
  const body = details.querySelector('p')!
  const announcement = status.textContent
  expect(announcement).toBe(prefix + head + '...')
  expect(summary.textContent).toBe(announcement)
  expect(summary.hasAttribute('title')).toBe(false)
  expect(status.nextElementSibling).toBe(details)
  expect(status.contains(body)).toBe(false)

  const style = document.createElement('style')
  style.textContent = readFileSync('src/styles/chat.css', 'utf8')
  document.head.append(style)
  document.body.append(bubble)
  try {
    const teaser = summary.querySelector('span')!
    // The hidden status line is positioned inside the note, not against the chat card outside
    // the scroller (that stretched the page's scroll height).
    expect(getComputedStyle(status).position).toBe('absolute')
    expect(getComputedStyle(status.parentElement!).position).toBe('relative')
    expect(getComputedStyle(teaser).display).not.toBe('none')
    summary.click()
    expect(details.open).toBe(true)
    expect(getComputedStyle(teaser).display).toBe('none')
    expect(body.textContent).toBe(text)
    expect(status.textContent).toBe(announcement)
  } finally {
    bubble.remove()
    style.remove()
  }
})
