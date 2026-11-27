import { useEffect, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import api, { serializeRepeatedParams } from './use-api'
import { useTask } from './use-other-resources'
import {
  CONTAINER_DELETE_TASK_TYPE,
  activeContainerDeletes,
  containerDeleteInvalidationKeys,
  shouldFinishContainerDelete,
} from './container-delete-policy'

// 331.2-13 (PERF-FIX-08): the three container DELETE routes answer 202 with a
// task id; the delete itself runs in the worker. These helpers are the one
// client-side source of truth for "this container is being deleted":
//
//   * the active delete tasks of the task list, filtered by target
//     (`task_type=DELETE&target_entity_type=…`), so a reload shows the same
//     state and a user who cannot see the task (its creator or a superuser
//     only) keeps seeing the container normally until it is gone;
//   * one watcher that invalidates the entity lists when the task ends and
//     reports success or failure once.
//
// The task list is polled while an active delete exists and not at all
// otherwise — the same 2 s cadence useTasks/useTask already use for active
// tasks.
//
// The decisions themselves live in `container-delete-policy.js`: this file
// imports React and axios, which a bare `node --test` run cannot resolve, and
// the pure rules are the part that must not regress silently.
export {
  CONTAINER_DELETE_ACTIVE_STATUSES,
  CONTAINER_DELETE_TASK_TYPE,
  CONTAINER_DELETE_TERMINAL_STATUSES,
  containerDeleteFailureMessage,
  containerDeleteWatchable,
} from './container-delete-policy'


const CONTAINER_PATHS = {
  object_type: '/object-types/',
  schema: '/schemas/',
  source: '/sources/',
}

// One confirm-dialog message names how many Objects the delete removes. The
// count comes from the same batch endpoint the sidebar uses (one request per
// container, no permission filtering of the rows the delete will remove).
async function containerObjectTypeIds(entityType, entityId) {
  if (entityType === 'object_type') return [entityId]
  if (entityType === 'schema') {
    const response = await api.get('/object-types/', {
      params: { schema_id: entityId, skip: 0, limit: 1000 },
    })
    return (response.data || []).map((objectType) => objectType.id)
  }
  if (entityType === 'source') {
    const schemas = await api.get('/schemas/', {
      params: { source_id: entityId, skip: 0, limit: 1000 },
    })
    const schemaIds = (schemas.data || []).map((schema) => schema.id)
    if (schemaIds.length === 0) return []
    const perSchema = await Promise.all(
      schemaIds.map((schemaId) =>
        api
          .get('/object-types/', { params: { schema_id: schemaId, skip: 0, limit: 1000 } })
          .then((response) => (response.data || []).map((objectType) => objectType.id))
      )
    )
    return perSchema.flat()
  }
  return []
}

export async function fetchContainerObjectCount(entityType, entityId) {
  const objectTypeIds = await containerObjectTypeIds(entityType, entityId)
  if (objectTypeIds.length === 0) return 0
  const response = await api.get('/objects/counts', {
    params: { object_type_ids: objectTypeIds },
    paramsSerializer: serializeRepeatedParams,
  })
  return Object.values(response.data || {}).reduce(
    (total, count) => total + Number(count || 0),
    0
  )
}

/**
 * The active delete tasks among the given containers, keyed by target id.
 *
 * A failure (no `tasks:read`, for example) is an empty answer on purpose: the
 * caller then renders the container normally, which is the same thing a user
 * who cannot see the task gets.
 */
export function useActiveContainerDeletes(entityType, entityIds) {
  const ids = (entityIds || []).filter(Boolean)
  const key = [...ids].sort().join(',')
  return useQuery({
    queryKey: ['container-deletes', entityType, key],
    queryFn: async () => {
      const response = await api.get('/tasks/', {
        params: {
          task_type: CONTAINER_DELETE_TASK_TYPE,
          target_entity_type: entityType,
          skip: 0,
          limit: 200,
        },
      })
      return activeContainerDeletes(response.data, ids)
    },
    enabled: ids.length > 0,
    retry: false,
    staleTime: 0,
    refetchInterval: (query) => {
      const active = query.state.data || {}
      return Object.keys(active).length > 0 ? 2000 : false
    },
  })
}

/**
 * Follow one admitted delete task to its end.
 *
 * `onFinished(task)` runs exactly once per task id, after the entity lists were
 * invalidated, so the caller can show the terminal message and navigate away.
 */
export function useContainerDeleteWatcher(taskId, { invalidateKeys = [], onFinished } = {}) {
  const queryClient = useQueryClient()
  const { data: task } = useTask(taskId || null)
  const settled = useRef(null)
  const finishedRef = useRef(onFinished)
  finishedRef.current = onFinished
  const keysRef = useRef(invalidateKeys)
  keysRef.current = invalidateKeys

  useEffect(() => {
    if (!shouldFinishContainerDelete(task, taskId, settled.current)) return
    settled.current = taskId
    for (const queryKey of containerDeleteInvalidationKeys(keysRef.current)) {
      queryClient.invalidateQueries({ queryKey })
    }
    finishedRef.current?.(task)
  }, [task, taskId, queryClient])

  return task
}

/** The DELETE route of one container kind; the body carries the task id. */
export function deleteContainerPath(entityType) {
  return CONTAINER_PATHS[entityType]
}

/**
 * Refresh the list that shows a container while somebody else deletes it.
 *
 * A delete another user admitted is not readable (`watchable: false`), so it
 * cannot be watched through `useTask`. The container itself is the observable
 * fact: refresh the list that shows it on the same 2 s cadence the other
 * delete views use, until the caller's row is gone.
 */
export function useForeignContainerDeletePoll(queryKeys, enabled) {
  const queryClient = useQueryClient()
  const keysRef = useRef(queryKeys)
  keysRef.current = queryKeys

  useEffect(() => {
    if (!enabled) return undefined
    const timer = setInterval(() => {
      for (const queryKey of keysRef.current) {
        queryClient.invalidateQueries({ queryKey })
      }
    }, 2000)
    return () => clearInterval(timer)
  }, [enabled, queryClient])
}

/**
 * The server's own message when it has one (a 409 while a container is being
 * deleted, a value lock, …), the caller's fallback otherwise.
 */
export function serverErrorText(error, fallback) {
  const detail = error?.response?.data?.detail
  return typeof detail === 'string' && detail ? detail : fallback
}
