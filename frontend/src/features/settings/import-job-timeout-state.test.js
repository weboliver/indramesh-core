import test from 'node:test'
import assert from 'node:assert/strict'

import {
  IMPORT_JOB_TIMEOUT_DEFAULT_SECONDS,
  IMPORT_JOB_TIMEOUT_MIN_SECONDS,
  IMPORT_JOB_TIMEOUT_MAX_SECONDS,
  parseJobTimeoutSeconds,
} from './import-job-timeout-state.js'

test('the range constants match the backend contract', () => {
  assert.equal(IMPORT_JOB_TIMEOUT_DEFAULT_SECONDS, 1800)
  assert.equal(IMPORT_JOB_TIMEOUT_MIN_SECONDS, 60)
  assert.equal(IMPORT_JOB_TIMEOUT_MAX_SECONDS, 86400)
})

test('parseJobTimeoutSeconds accepts whole seconds inside the range', () => {
  assert.equal(parseJobTimeoutSeconds(60), 60)
  assert.equal(parseJobTimeoutSeconds(1800), 1800)
  assert.equal(parseJobTimeoutSeconds(86400), 86400)
  assert.equal(parseJobTimeoutSeconds('3600'), 3600)
  assert.equal(parseJobTimeoutSeconds(' 1800 '), 1800)
  assert.equal(parseJobTimeoutSeconds('01800'), 1800)
})

test('parseJobTimeoutSeconds rejects the edges and every non-whole shape', () => {
  assert.equal(parseJobTimeoutSeconds(59), null)
  assert.equal(parseJobTimeoutSeconds(86401), null)
  assert.equal(parseJobTimeoutSeconds('59'), null)
  assert.equal(parseJobTimeoutSeconds('86401'), null)
  assert.equal(parseJobTimeoutSeconds(60.5), null)
  assert.equal(parseJobTimeoutSeconds('-60'), null)
  assert.equal(parseJobTimeoutSeconds(true), null)
  assert.equal(parseJobTimeoutSeconds(false), null)
  assert.equal(parseJobTimeoutSeconds(''), null)
  assert.equal(parseJobTimeoutSeconds('   '), null)
  assert.equal(parseJobTimeoutSeconds('abc'), null)
  assert.equal(parseJobTimeoutSeconds('1e3'), null)
  assert.equal(parseJobTimeoutSeconds(null), null)
  assert.equal(parseJobTimeoutSeconds(undefined), null)
})
