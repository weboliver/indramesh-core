import { describe, it } from 'node:test'
import assert from 'node:assert/strict'

import { chosenKeygen, schemaNameToKeygen } from './schema-keygen.js'

describe('schemaNameToKeygen', () => {
  it('matches the backend slug rules', () => {
    assert.equal(schemaNameToKeygen('IT Service Management'), 'it-service-management')
    assert.equal(schemaNameToKeygen('Übersicht 2026!'), 'bersicht-2026')
    assert.equal(schemaNameToKeygen('  --CMDB--  '), 'cmdb')
  })

  it('falls back to schema for an empty slug', () => {
    assert.equal(schemaNameToKeygen(''), 'schema')
    assert.equal(schemaNameToKeygen('!!!'), 'schema')
    assert.equal(schemaNameToKeygen(undefined), 'schema')
  })
})

describe('chosenKeygen', () => {
  it('trims a chosen value and drops a blank one', () => {
    assert.equal(chosenKeygen('  ITSM '), 'ITSM')
    assert.equal(chosenKeygen('   '), undefined)
    assert.equal(chosenKeygen(null), undefined)
  })
})
