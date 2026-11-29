import { describe, it } from 'node:test'
import assert from 'node:assert/strict'

import {
  REPORT_ERROR_PAGE_SIZE,
  parseImportReport,
  reportAsJson,
  visibleErrors,
} from './import-report.js'

const reportJson = JSON.stringify({
  counts: { created: 1, updated: 2, unchanged: 3, failed: 1 },
  errors: [
    { row_number: 1, reason: 'first' },
    { row_number: 4, reason: 'second' },
  ],
})

const errors = (count) =>
  Array.from({ length: count }, (_, i) => ({ row_number: i + 1, reason: `row ${i + 1}` }))

describe('parseImportReport', () => {
  it('reads the report object with its four counters and its errors', () => {
    const report = parseImportReport(reportJson)

    assert.deepEqual(report.counts, { created: 1, updated: 2, unchanged: 3, failed: 1 })
    assert.equal(report.errors.length, 2)
    assert.equal(report.errors[1].reason, 'second')
    assert.equal(report.legacy, false)
    assert.equal(report.raw, null)
  })

  it('reads a bare legacy array and marks it as legacy without counters', () => {
    const report = parseImportReport('[{"row_number":2,"reason":"legacy"}]')

    assert.equal(report.counts, null)
    assert.equal(report.errors.length, 1)
    assert.equal(report.errors[0].reason, 'legacy')
    assert.equal(report.legacy, true)
    assert.equal(report.raw, null)
  })

  it('keeps a plain-text message as raw text instead of throwing', () => {
    const report = parseImportReport('Import aborted: schema mismatch')

    assert.equal(report.raw, 'Import aborted: schema mismatch')
    assert.equal(report.counts, null)
    assert.deepEqual(report.errors, [])
    assert.equal(report.legacy, true)
  })

  it('treats a missing or empty value as an empty report', () => {
    for (const value of [null, undefined, '']) {
      const report = parseImportReport(value)
      assert.equal(report.counts, null)
      assert.deepEqual(report.errors, [])
      assert.equal(report.legacy, false)
      assert.equal(report.raw, null)
    }
  })

  it('treats JSON that is neither object nor array as raw text', () => {
    const report = parseImportReport('42')

    assert.equal(report.raw, '42')
    assert.deepEqual(report.errors, [])
    assert.equal(report.legacy, true)
  })

  it('treats an object without an errors array as a report with no errors', () => {
    const report = parseImportReport('{"counts":{"created":1,"updated":0,"unchanged":0,"failed":0}}')

    assert.equal(report.counts.created, 1)
    assert.deepEqual(report.errors, [])
    assert.equal(report.legacy, false)
  })

  it('keeps every entry of a long report', () => {
    const report = parseImportReport(
      JSON.stringify({ counts: { created: 0, updated: 0, unchanged: 0, failed: 400 }, errors: errors(400) })
    )

    assert.equal(report.errors.length, 400)
  })
})

describe('visibleErrors', () => {
  it('shows the first page of a long list and counts the rest', () => {
    const { shown, remaining } = visibleErrors(errors(250))

    assert.equal(REPORT_ERROR_PAGE_SIZE, 200)
    assert.equal(shown.length, 200)
    assert.equal(remaining, 50)
    assert.equal(shown[199].row_number, 200)
  })

  it('shows a short list whole and reports nothing remaining', () => {
    const { shown, remaining } = visibleErrors(errors(3))

    assert.equal(shown.length, 3)
    assert.equal(remaining, 0)
  })

  it('reports nothing remaining for an empty or missing list', () => {
    assert.deepEqual(visibleErrors([]), { shown: [], remaining: 0 })
    assert.deepEqual(visibleErrors(undefined), { shown: [], remaining: 0 })
  })
})

describe('reportAsJson', () => {
  it('pairs the counters with the complete error list', () => {
    const payload = reportAsJson({ created: 1, updated: 0, unchanged: 0, failed: 2 }, errors(2))

    assert.equal(payload.counts.created, 1)
    assert.equal(payload.errors.length, 2)
  })

  it('keeps a legacy report without counters downloadable', () => {
    const payload = reportAsJson(null, errors(1))

    assert.equal(payload.counts, null)
    assert.equal(payload.errors.length, 1)
  })
})
