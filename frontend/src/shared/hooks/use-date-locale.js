// Phase 333 (D-11, MT-14): the rendered date format follows the chosen interface
// language, never the browser locale. 1.0.1 asked Intl for `undefined`, so a German
// interface on an en-US browser rendered `11/25/2026`; the three hooks and the two
// profile API-client sites resolve their locale here instead.
//
// The timezone is a second, independent input: it still comes from
// `system_settings.default_timezone`. This module never touches it.
//
// No React import on purpose — `node --test` exercises exactly these functions, and
// the hooks call them, so the suite proves the shipped behaviour rather than a
// parallel implementation.

// BCP-47 shape after trimming and lowercasing. The app stores language codes
// lowercased (`lowerCaseLng` in shared/lib/i18n.js), so `pt-br` must pass through
// unchanged instead of being canonicalised to `pt-BR`.
const BCP47_SHAPE = /^[a-z]{2,3}(-[a-z0-9]{2,8})*$/

const FALLBACK_LOCALE = 'en'
const FALLBACK_VALUE = '-'

export function resolveDateLocale(language) {
  const code = typeof language === 'string' ? language.trim().toLowerCase() : ''
  if (!code || !BCP47_SHAPE.test(code)) return FALLBACK_LOCALE
  // The shape check alone would let `xx` through, and Intl then formats with the
  // browser locale instead of failing — the exact fallback MT-14 reported.
  // supportedLocalesOf answers whether ICU really knows the code.
  try {
    if (Intl.DateTimeFormat.supportedLocalesOf([code]).length === 0) return FALLBACK_LOCALE
  } catch {
    return FALLBACK_LOCALE
  }
  return code
}

// A timestamp without the trailing `Z` is read as UTC — the convention every caller
// of the three hooks has always relied on (the backend stores naive UTC strings).
function toDate(value) {
  if (value instanceof Date) return value
  const text = String(value)
  return new Date(text.endsWith('Z') ? text : `${text}Z`)
}

export function formatInLocale(locale, timeZone, value, options = {}) {
  if (!value) return FALLBACK_VALUE
  const date = toDate(value)
  if (Number.isNaN(date.getTime())) return FALLBACK_VALUE
  return new Intl.DateTimeFormat(locale, { timeZone, ...options }).format(date)
}
