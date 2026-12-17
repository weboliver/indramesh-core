// Aggregate-statement boundary helpers (G-341-5). Pure ESM: no imports, no
// React, no DOM.
//
// AGGREGATE_ENDPOINT is the one literal shared by the three render sites that
// name the destination of the statement: the pre-Enter notice in the search
// tab, the syntax help's Aggregate section, and the after-Enter
// WRONG_STATEMENT_FORM answer. One constant, so the three can never drift.

export const AGGREGATE_ENDPOINT = 'POST /api/v1/aql/aggregate'

const AGGREGATE_KEYWORD = 'aggregate'

/**
 * Mirrors backend/app/aql/suggest.py::_start_for — the rule that switches the
 * autocomplete into its aggregate start. The pre-Enter notice must appear at
 * exactly the same moments, so this is the frontend copy of that authority:
 * the stripped, lowercased text either has `aggregate` as its first
 * whitespace-delimited word or is itself a prefix of `aggregate`.
 *
 * @param {string} text live draft text
 * @returns {boolean}
 */
export function isAggregateDraft(text) {
  const stripped = String(text ?? '').trim().toLowerCase()
  if (!stripped) return false
  if (stripped.split(/\s+/, 1)[0] === AGGREGATE_KEYWORD) return true
  return AGGREGATE_KEYWORD.startsWith(stripped)
}
