import { describe, it } from 'node:test'
import assert from 'node:assert/strict'

import {
  CONTAINER_DELETE_ACTIVE_STATUSES,
  CONTAINER_DELETE_TERMINAL_STATUSES,
  CONTAINER_DELETE_TASK_TYPE,
  activeContainerDeletes,
  containerDeleteFailureMessage,
  containerDeleteInvalidationKeys,
  containerDeleteWatchable,
  isContainerDeleteActive,
  isContainerDeleteFinished,
  shouldFinishContainerDelete,
} from './container-delete-policy.js'

// The DELETE task of an interrupted container: terminal, with the server's own
// wording. Copied from the API's answer on purpose — the UI must render that
// message, not a generic one.
const SERVER_MESSAGE =
  'Delete interrupted (worker stopped) — nothing was deleted; start the delete again'

function deleteTask(overrides = {}) {
  return {
    task_id: 'task-1',
    tasktype: 'DELETE',
    target_entity_type: 'object_type',
    target_entity_id: 'ot-1',
    current_status: 'RUNNING',
    ...overrides,
  }
}

describe('container delete policy', () => {
  it('queries the task list for the DELETE type the routes produce', () => {
    assert.equal(CONTAINER_DELETE_TASK_TYPE, 'DELETE')
  })

  it('marks a container as being deleted only while its task is PENDING or RUNNING', () => {
    assert.deepEqual(
      [...CONTAINER_DELETE_ACTIVE_STATUSES].sort(),
      ['PENDING', 'RUNNING']
    )
    assert.equal(isContainerDeleteActive(deleteTask({ current_status: 'PENDING' })), true)
    assert.equal(isContainerDeleteActive(deleteTask({ current_status: 'RUNNING' })), true)
    for (const status of ['FAILED', 'DEAD_LETTER', 'SUCCESS', 'PARTIAL_SUCCESS', undefined]) {
      assert.equal(
        isContainerDeleteActive(deleteTask({ current_status: status })),
        false,
        `${String(status)} must not count as an active delete`
      )
    }
  })

  it('treats FAILED and DEAD_LETTER as terminal, exactly like SUCCESS', () => {
    assert.deepEqual(
      [...CONTAINER_DELETE_TERMINAL_STATUSES].sort(),
      ['DEAD_LETTER', 'FAILED', 'PARTIAL_SUCCESS', 'SUCCESS']
    )
    for (const status of CONTAINER_DELETE_TERMINAL_STATUSES) {
      assert.equal(isContainerDeleteFinished(deleteTask({ current_status: status })), true)
    }
    // An interrupted delete is terminal, and a task that is still moving is not.
    assert.equal(isContainerDeleteFinished(deleteTask({ current_status: 'FAILED' })), true)
    assert.equal(isContainerDeleteFinished(deleteTask({ current_status: 'PENDING' })), false)
    assert.equal(isContainerDeleteFinished(deleteTask({ current_status: 'RUNNING' })), false)
    assert.equal(isContainerDeleteFinished(undefined), false)
  })

  it('drops an interrupted container from the active-delete map', () => {
    const tasks = [
      deleteTask({ task_id: 'running', target_entity_id: 'ot-1' }),
      deleteTask({
        task_id: 'interrupted',
        target_entity_id: 'ot-2',
        current_status: 'FAILED',
        error_message: SERVER_MESSAGE,
      }),
    ]

    const active = activeContainerDeletes(tasks, ['ot-1', 'ot-2'])

    assert.deepEqual(Object.keys(active), ['ot-1'])
    assert.equal(active['ot-1'].task_id, 'running')

    // A FAILED task alone — the interrupted delete — leaves nothing active:
    // the row is rendered normally again instead of staying "Deleting…".
    assert.deepEqual(
      activeContainerDeletes([tasks[1]], ['ot-2']),
      {}
    )
    // Containers the caller did not ask about are never added.
    assert.deepEqual(activeContainerDeletes(tasks, ['ot-3']), {})
    // A finished SUCCESS task is no more active than a FAILED one.
    assert.deepEqual(
      activeContainerDeletes(
        [deleteTask({ current_status: 'SUCCESS' })],
        ['ot-1']
      ),
      {}
    )
  })

  it('never starts a watcher for a watchable: false answer', () => {
    assert.equal(containerDeleteWatchable({ task_id: 'task-1', watchable: false }), false)
    assert.equal(containerDeleteWatchable({ task_id: 'task-1', watchable: true }), true)
    // An older server that does not send the field is treated as watchable.
    assert.equal(containerDeleteWatchable({ task_id: 'task-1' }), true)
    assert.equal(containerDeleteWatchable(undefined), true)
  })

  it('finishes a FAILED task once and not again on the next poll', () => {
    const failed = deleteTask({ current_status: 'FAILED', error_message: SERVER_MESSAGE })

    assert.equal(shouldFinishContainerDelete(failed, 'task-1', null), true)
    assert.equal(shouldFinishContainerDelete(failed, 'task-1', 'task-0'), true)
    assert.equal(shouldFinishContainerDelete(failed, 'task-1', 'task-1'), false)

    // Only a terminal task finishes; a PENDING/RUNNING one never does.
    assert.equal(
      shouldFinishContainerDelete(deleteTask({ current_status: 'RUNNING' }), 'task-1', null),
      false
    )
    assert.equal(shouldFinishContainerDelete(deleteTask(), null, null), false)
    assert.equal(shouldFinishContainerDelete(undefined, 'task-1', null), false)
  })

  it("invalidates the caller's lists and the two delete views when a task ends", () => {
    assert.deepEqual(containerDeleteInvalidationKeys([['schemas'], ['sources']]), [
      ['schemas'],
      ['sources'],
      ['tasks'],
      ['container-deletes'],
    ])
    assert.deepEqual(containerDeleteInvalidationKeys(), [
      ['tasks'],
      ['container-deletes'],
    ])
  })

  it("shows the server's own message for a failed task, the fallback otherwise", () => {
    assert.equal(
      containerDeleteFailureMessage({ error_message: SERVER_MESSAGE }, 'fallback'),
      SERVER_MESSAGE
    )
    assert.equal(containerDeleteFailureMessage({ error_message: null }, 'fallback'), 'fallback')
    assert.equal(containerDeleteFailureMessage({ error_message: '' }, 'fallback'), 'fallback')
    assert.equal(containerDeleteFailureMessage({ error_message: 42 }, 'fallback'), 'fallback')
    assert.equal(containerDeleteFailureMessage(undefined, 'fallback'), 'fallback')
  })
})
