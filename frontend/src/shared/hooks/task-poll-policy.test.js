import { describe, it } from 'node:test'
import assert from 'node:assert/strict'

import * as policy from './task-poll-policy.js'

const {
  TASK_POLL_BACKOFF_CAP_MS,
  TASK_POLL_INTERVAL_MS,
  TASK_POLL_STOP_HTTP_STATUSES,
  taskPollInterval,
} = policy

function httpError(status) {
  return Object.assign(new Error(`HTTP ${status}`), { response: { status } })
}

describe('task poll policy', () => {
  it('exports no status list it does not decide with', () => {
    assert.equal('TASK_POLL_TERMINAL_STATUSES' in policy, false)
  })

  it('keeps a 2000 ms cadence and a 30000 ms backoff cap', () => {
    assert.equal(TASK_POLL_INTERVAL_MS, 2000)
    assert.equal(TASK_POLL_BACKOFF_CAP_MS, 30000)
  })

  it('stops on 401, 403 and 404', () => {
    assert.deepEqual([...TASK_POLL_STOP_HTTP_STATUSES].sort(), [401, 403, 404])
    for (const status of TASK_POLL_STOP_HTTP_STATUSES) {
      assert.equal(
        taskPollInterval({ status: 'error', error: httpError(status), failureCount: 3 }),
        false
      )
    }
  })

  it('stops on any other 4xx', () => {
    assert.equal(
      taskPollInterval({ status: 'error', error: httpError(400), failureCount: 1 }),
      false
    )
  })

  it('continues with a backoff on a 5xx', () => {
    assert.equal(
      taskPollInterval({ status: 'error', error: httpError(500), failureCount: 1 }),
      TASK_POLL_INTERVAL_MS
    )
  })

  it('continues with a backoff on 429', () => {
    assert.equal(
      taskPollInterval({ status: 'error', error: httpError(429), failureCount: 1 }),
      TASK_POLL_INTERVAL_MS
    )
  })

  it('continues with a backoff on a network error (no response)', () => {
    assert.equal(
      taskPollInterval({
        status: 'error',
        error: new Error('Network Error'),
        failureCount: 1,
      }),
      TASK_POLL_INTERVAL_MS
    )
  })

  it('grows the backoff with the failure count and caps it', () => {
    const intervals = [1, 2, 3, 4].map((failureCount) =>
      taskPollInterval({ status: 'error', error: httpError(503), failureCount })
    )
    assert.deepEqual(intervals, [2000, 4000, 8000, 16000])
    assert.equal(
      taskPollInterval({ status: 'error', error: httpError(503), failureCount: 5 }),
      TASK_POLL_BACKOFF_CAP_MS
    )
    assert.equal(
      taskPollInterval({ status: 'error', error: httpError(503), failureCount: 99 }),
      TASK_POLL_BACKOFF_CAP_MS
    )
  })

  it('keeps the base cadence before the first payload', () => {
    assert.equal(taskPollInterval({ status: 'pending' }), TASK_POLL_INTERVAL_MS)
    assert.equal(taskPollInterval({ status: 'success' }), TASK_POLL_INTERVAL_MS)
  })

  it('keeps the base cadence while the task is PENDING or RUNNING', () => {
    for (const current_status of ['PENDING', 'RUNNING']) {
      assert.equal(
        taskPollInterval({ status: 'success', data: { current_status } }),
        TASK_POLL_INTERVAL_MS
      )
    }
  })

  it('stops on a terminal status', () => {
    const TERMINAL_STATUSES = ['SUCCESS', 'PARTIAL_SUCCESS', 'FAILED', 'DEAD_LETTER']
    for (const current_status of TERMINAL_STATUSES) {
      assert.equal(taskPollInterval({ status: 'success', data: { current_status } }), false)
    }
  })

  it('fails closed on an unknown payload', () => {
    assert.equal(
      taskPollInterval({ status: 'success', data: { current_status: 'SOMETHING_NEW' } }),
      false
    )
  })
})
