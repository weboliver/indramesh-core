import { describe, it } from 'node:test'
import assert from 'node:assert/strict'

import { isInternalTargetLocked, readInternalTargetFlag, withInternalTargetFlag } from './internal-target.js'

describe('readInternalTargetFlag', () => {
  it('accepts only the boolean true', () => {
    assert.equal(readInternalTargetFlag({ allow_internal_target: true }), true)
    assert.equal(readInternalTargetFlag({ allow_internal_target: 'true' }), false)
    assert.equal(readInternalTargetFlag({ allow_internal_target: 1 }), false)
    assert.equal(readInternalTargetFlag(null), false)
  })
})

describe('withInternalTargetFlag', () => {
  it('sets the flag and keeps the other config keys', () => {
    const config = { last_synced_at: 'x' }
    assert.deepEqual(withInternalTargetFlag(config, true), { last_synced_at: 'x', allow_internal_target: true })
    assert.deepEqual(config, { last_synced_at: 'x' })
  })

  it('removes the flag instead of writing false', () => {
    assert.deepEqual(withInternalTargetFlag({ a: 1, allow_internal_target: true }, false), { a: 1 })
    assert.deepEqual(withInternalTargetFlag(undefined, false), {})
  })
})

describe('isInternalTargetLocked', () => {
  const flagged = { allow_internal_target: true }

  it('locks a stored waiver while the URL is unchanged or left blank', () => {
    const base = { persistedConfig: flagged, persistedUrl: 'http://jira:8080/' }
    assert.equal(isInternalTargetLocked({ ...base, draftUrl: 'http://jira:8080/' }), true)
    assert.equal(isInternalTargetLocked({ ...base, draftUrl: '  http://jira:8080/ ' }), true)
    assert.equal(isInternalTargetLocked({ ...base, draftUrl: '' }), true)
    assert.equal(isInternalTargetLocked({ ...base, draftUrl: 'HTTP://jira:8080' }), true)
  })

  it('unlocks once the URL changes or nothing is stored', () => {
    assert.equal(
      isInternalTargetLocked({ persistedConfig: flagged, persistedUrl: 'http://jira:8080/', draftUrl: 'https://jira.example.com' }),
      false,
    )
    assert.equal(isInternalTargetLocked({ persistedConfig: {}, persistedUrl: 'http://jira:8080/', draftUrl: 'http://jira:8080/' }), false)
    assert.equal(isInternalTargetLocked({}), false)
  })
})
