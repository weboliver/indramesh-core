// The decisions behind the container-delete UI (331.2-13/-16), kept free of
// React and axios so `node --test` can import this module directly — the hook
// file imports both, and a bare Node run resolves neither (the app's import
// specifiers are bundler-style, without file extensions).
//
// One rule runs through all of it: a container "is being deleted" only while
// its DELETE task is PENDING or RUNNING. A FAILED or DEAD_LETTER task is an
// interrupted delete — terminal, and the row is rendered normally again on the
// next refresh, without waiting for a reload.

export const CONTAINER_DELETE_TASK_TYPE = 'DELETE'
export const CONTAINER_DELETE_ACTIVE_STATUSES = new Set(['PENDING', 'RUNNING'])
export const CONTAINER_DELETE_TERMINAL_STATUSES = new Set([
  'SUCCESS',
  'PARTIAL_SUCCESS',
  'FAILED',
  'DEAD_LETTER',
])

/** Whether this task still holds its container in the "being deleted" state. */
export function isContainerDeleteActive(task) {
  return CONTAINER_DELETE_ACTIVE_STATUSES.has(task?.current_status)
}

/** Whether the task has reached a state it will not leave on its own. */
export function isContainerDeleteFinished(task) {
  return CONTAINER_DELETE_TERMINAL_STATUSES.has(task?.current_status)
}

/**
 * The active delete tasks among the given containers, keyed by target id.
 *
 * The task list carries every delete the caller may read; only the wanted
 * containers and only PENDING/RUNNING tasks count. A FAILED task for a wanted
 * container therefore yields no entry — the container is not "being deleted".
 */
export function activeContainerDeletes(tasks, entityIds) {
  const wanted = new Set((entityIds || []).filter(Boolean))
  const active = {}
  for (const task of tasks || []) {
    if (!wanted.has(task.target_entity_id)) continue
    if (!isContainerDeleteActive(task)) continue
    active[task.target_entity_id] = task
  }
  return active
}

/**
 * Whether the 202 answer says this caller may read the task it carries.
 *
 * The server answers `watchable` from its own task-visibility rule (the task's
 * creator or a superuser). A client that follows a task it cannot read polls a
 * 404 forever: the toast never fires and the container list never refreshes.
 * Only an older server that does not send the field at all is treated as
 * watchable.
 */
export function containerDeleteWatchable(admission) {
  return admission?.watchable !== false
}

/**
 * Whether this render is the one that finishes the watcher for this task.
 *
 * The watcher must invalidate the lists and report the terminal state exactly
 * once per task id: `settledTaskId` is the id it already finished. A PENDING or
 * RUNNING task finishes nothing however often it is polled.
 */
export function shouldFinishContainerDelete(task, taskId, settledTaskId) {
  if (!taskId || !task) return false
  if (!isContainerDeleteFinished(task)) return false
  return settledTaskId !== taskId
}

/**
 * Every query key a terminal delete task invalidates.
 *
 * The caller's own lists (the container and its neighbours) come first, then
 * the task list that carries the delete and the active-delete map that marks
 * containers as being deleted.
 */
export function containerDeleteInvalidationKeys(invalidateKeys) {
  return [...(invalidateKeys || []), ['tasks'], ['container-deletes']]
}

/**
 * The server's own terminal message when it has one, the caller's fallback
 * otherwise — a FAILED delete task carries the reason in `error_message`.
 */
export function containerDeleteFailureMessage(task, fallback) {
  const message = task?.error_message
  return typeof message === 'string' && message ? message : fallback
}
