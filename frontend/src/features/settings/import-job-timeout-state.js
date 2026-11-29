// Pure, dependency-free state helper for the Import job runtime card in the
// Settings page's System Settings section. The validator lives here — and only
// here — so the 60..86400 range check is provable with plain node:test, without
// a JSX test harness (the `logging-level-state.js` precedent).
//
// The unit is whole seconds everywhere: the setting stores a decimal string
// without a unit, the card shows the number next to its own "seconds" label,
// and nothing converts to minutes.

// Mirrors DEFAULT_IMPORT_JOB_TIMEOUT_SECONDS in
// backend/app/services/import_job_budget.py — the single backend source.
export const IMPORT_JOB_TIMEOUT_DEFAULT_SECONDS = 1800

// Mirrors MIN_/MAX_IMPORT_JOB_TIMEOUT_SECONDS in the same backend module.
export const IMPORT_JOB_TIMEOUT_MIN_SECONDS = 60
export const IMPORT_JOB_TIMEOUT_MAX_SECONDS = 86400

/**
 * Accepts only a whole number of seconds in 60..86400. Accepts a number or a
 * numeric string (trimmed, leading zeros allowed) and returns the integer, or
 * null for everything else — fractions, negatives, booleans, empty and
 * non-numeric input, and values outside the range.
 */
export function parseJobTimeoutSeconds(value) {
  if (typeof value !== 'string' && typeof value !== 'number') return null
  const trimmed = String(value).trim()
  if (!/^\d+$/.test(trimmed)) return null
  const seconds = Number(trimmed)
  if (
    !Number.isInteger(seconds) ||
    seconds < IMPORT_JOB_TIMEOUT_MIN_SECONDS ||
    seconds > IMPORT_JOB_TIMEOUT_MAX_SECONDS
  ) {
    return null
  }
  return seconds
}
