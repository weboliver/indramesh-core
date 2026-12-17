import { describe, it } from 'node:test'
import assert from 'node:assert/strict'

import { AGGREGATE_ENDPOINT, isAggregateDraft } from './aql-aggregate.js'

describe('isAggregateDraft', () => {
  it('accepts the complete keyword in mixed case with and without a projection', () => {
    assert.equal(isAggregateDraft('aggregate'), true)
    assert.equal(isAggregateDraft('AGGREGATE'), true)
    assert.equal(isAggregateDraft('Aggregate count() BY name'), true)
    assert.equal(
      isAggregateDraft('AGGREGATE count(), sum("Cost") BY "Purchase date" PER week'),
      true
    )
  })

  it('accepts every prefix of the keyword from A through AGGREGAT', () => {
    for (let length = 1; length < 'aggregate'.length; length += 1) {
      const prefix = 'aggregate'.slice(0, length)
      assert.equal(isAggregateDraft(prefix), true, `prefix ${prefix}`)
    }
  })

  it('ignores leading and trailing whitespace', () => {
    assert.equal(isAggregateDraft('   AGG  '), true)
    assert.equal(isAggregateDraft('\n\tAGGREGATE count() BY name\n'), true)
  })

  it('rejects empty text, normal queries and near-miss words', () => {
    assert.equal(isAggregateDraft(''), false)
    assert.equal(isAggregateDraft('   '), false)
    assert.equal(isAggregateDraft('Name = "x"'), false)
    assert.equal(isAggregateDraft('aggregateX'), false)
    assert.equal(isAggregateDraft('aggregate_extra'), false)
  })
})

describe('AGGREGATE_ENDPOINT', () => {
  it('names the aggregation endpoint', () => {
    assert.equal(AGGREGATE_ENDPOINT, 'POST /api/v1/aql/aggregate')
  })
})
