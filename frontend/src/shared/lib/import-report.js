// Reader for `Import.error_message` as written by the CSV import executor.
//
// One JSON object per run:
//   { "counts": {"created","updated","unchanged","failed"},
//     "errors": [{"row_number", "reason"}] }
//
// Historical rows hold a bare JSON array of the same error entries (the format
// before the report object existed), and a whole-run exception leaves a plain
// text message. All three shapes reach this module, so it never throws.

// How many error entries the surface may render at once. The list itself stays
// complete in memory — only the display is bounded, and the rest is summarised
// as "N more".
export const REPORT_ERROR_PAGE_SIZE = 200

export function parseImportReport(errorMessage) {
  if (!errorMessage) {
    return { counts: null, errors: [], legacy: false, raw: null }
  }

  let parsed
  try {
    parsed = JSON.parse(errorMessage)
  } catch {
    return { counts: null, errors: [], legacy: true, raw: errorMessage }
  }

  if (Array.isArray(parsed)) {
    return { counts: null, errors: parsed, legacy: true, raw: null }
  }
  if (parsed && typeof parsed === 'object') {
    return {
      counts: parsed.counts ?? null,
      errors: Array.isArray(parsed.errors) ? parsed.errors : [],
      legacy: false,
      raw: null,
    }
  }
  return { counts: null, errors: [], legacy: true, raw: errorMessage }
}

export function visibleErrors(errors, limit = REPORT_ERROR_PAGE_SIZE) {
  const list = Array.isArray(errors) ? errors : []
  return {
    shown: list.slice(0, limit),
    remaining: Math.max(list.length - limit, 0),
  }
}

// The download payload. Deliberately JSON: a spreadsheet would evaluate a cell
// that starts with =, +, - or @ from a CSV cell as a formula.
export function reportAsJson(counts, errors) {
  return {
    counts: counts ?? null,
    errors: Array.isArray(errors) ? errors : [],
  }
}
