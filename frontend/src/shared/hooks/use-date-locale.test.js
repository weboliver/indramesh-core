import { describe, it } from 'node:test'
import assert from 'node:assert/strict'

import { formatInLocale, resolveDateLocale } from './use-date-locale.js'

// 2026-11-25T13:03:00Z — 13:03 in UTC, 14:03 in Berlin. One fixed instant keeps the
// separator assertions free of any dependency on when the suite runs.
const INSTANT = '2026-11-25T13:03:00Z'

// Year/month/day only: the plan pins the *order* (day-first vs. month-first), not the
// translated month names or a full string, so an ICU update cannot make this brittle.
const DATE_ONLY = { year: 'numeric', month: '2-digit', day: '2-digit' }

const CLOCK = { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }

describe('resolveDateLocale', () => {
  it('passes a known two-letter language through unchanged', () => {
    assert.equal(resolveDateLocale('de'), 'de')
    assert.equal(resolveDateLocale('en'), 'en')
  })

  it('keeps a hyphenated lowercased code — the app stores pt-br, not pt-BR', () => {
    // `lowerCaseLng` in shared/lib/i18n.js keeps the stored code lowercased; a
    // canonicalisation here would make the resolver disagree with the dictionaries.
    assert.equal(resolveDateLocale('pt-br'), 'pt-br')
  })

  it('lowercases an upper-case code so DE and de behave alike', () => {
    assert.equal(resolveDateLocale('DE'), 'de')
  })

  it('falls back to en for empty, null, undefined, non-string and malformed input', () => {
    for (const value of ['', '   ', null, undefined, 42, {}, 'not a tag!']) {
      assert.equal(
        resolveDateLocale(value),
        'en',
        `expected the en fallback for ${JSON.stringify(value)}`
      )
    }
  })

  it('falls back to en for a well-formed but unsupported code', () => {
    // Shape-checking alone lets these through, and Intl.DateTimeFormat then
    // formats with the browser locale instead of failing — the MT-14 defect.
    assert.equal(resolveDateLocale('xx'), 'en')
    assert.equal(resolveDateLocale('zz-ZZ'), 'en')
  })
})

describe('formatInLocale', () => {
  it('renders the day-first German order for a German locale', () => {
    const rendered = formatInLocale('de', 'Europe/Berlin', INSTANT, DATE_ONLY)
    assert.ok(
      rendered.startsWith('25.11.2026'),
      `expected a day-first date for de, got ${JSON.stringify(rendered)}`
    )
  })

  it('renders the month-first US order for an English locale, same instant', () => {
    const rendered = formatInLocale('en', 'Europe/Berlin', INSTANT, DATE_ONLY)
    assert.ok(
      rendered.startsWith('11/25/2026'),
      `expected a month-first date for en, got ${JSON.stringify(rendered)}`
    )
  })

  it('applies the configured timezone independently of the locale', () => {
    // Numeric difference of the two rendered hours: Berlin is one hour ahead of UTC
    // on this date, so the timezone is still an input of its own.
    const utcHour = Number(formatInLocale('de', 'UTC', INSTANT, CLOCK).slice(0, 2))
    const berlinHour = Number(formatInLocale('de', 'Europe/Berlin', INSTANT, CLOCK).slice(0, 2))
    assert.equal(berlinHour - utcHour, 1)
  })

  it('returns the fallback for an empty value and never throws for an unparseable one', () => {
    assert.equal(formatInLocale('de', 'UTC', ''), '-')
    assert.equal(formatInLocale('de', 'UTC', null), '-')
    assert.equal(formatInLocale('de', 'UTC', 'not a timestamp'), '-')
  })

  it('reads a naive timestamp as UTC, the convention the hooks have always used', () => {
    assert.equal(formatInLocale('de', 'UTC', '2026-11-25T13:03:00', CLOCK), '13:03')
    assert.equal(formatInLocale('de', 'Europe/Berlin', '2026-11-25T13:03:00', CLOCK), '14:03')
  })
})
