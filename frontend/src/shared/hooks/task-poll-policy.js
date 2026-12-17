// The task-detail polling decision (332.2, D-13), kept free of the UI framework
// and the HTTP client so `node --test` can import this module directly — the
// hook file imports both, and a bare Node run resolves neither.
//
// One rule runs through it: a transient failure (network/timeout, 429, 5xx)
// must not freeze a running task's detail page. It continues with a bounded
// exponential backoff instead. An auth/not-found answer (401/403/404) and a
// terminal task stop the poll — retrying them every two seconds would poll a
// settled outcome for the lifetime of the page (331.2-16 WR-05).
//
// The policy decides with the active set and fails closed on everything else,
// so it exports no terminal-status list: that list would be a second, unused
// source of truth beside the decision (332.2 IN-03). The terminal statuses are
// the test's own contract, not a constant the module must keep in step.

export const TASK_POLL_INTERVAL_MS = 2000
export const TASK_POLL_BACKOFF_CAP_MS = 30000
export const TASK_POLL_STOP_HTTP_STATUSES = [401, 403, 404]

const TASK_POLL_ACTIVE_STATUSES = new Set(['PENDING', 'RUNNING'])

// The first transient failure retries at the base cadence; every further one
// doubles the wait until the cap. A missing count is treated as the first.
function transientBackoff(failureCount) {
  const exponent = Math.max(0, (failureCount || 0) - 1)
  return Math.min(
    TASK_POLL_INTERVAL_MS * Math.pow(2, exponent),
    TASK_POLL_BACKOFF_CAP_MS
  )
}

/**
 * The refetch interval for one task-detail query, or `false` to stop polling.
 *
 * `status`/`data`/`error` are TanStack Query's query-state fields; `failureCount`
 * is `query.state.fetchFailureCount`. The function is pure: same input, same
 * answer, no clock and no module state.
 */
export function taskPollInterval({ status, data, error, failureCount } = {}) {
  if (status === 'error' || error) {
    const httpStatus = error?.response?.status
    if (typeof httpStatus === 'number') {
      if (TASK_POLL_STOP_HTTP_STATUSES.includes(httpStatus)) return false
      if (httpStatus === 429) return transientBackoff(failureCount)
      if (httpStatus >= 500 && httpStatus < 600) return transientBackoff(failureCount)
      // Any other 4xx is a settled client error; anything unrecognised fails
      // closed rather than becoming a hot loop.
      return false
    }
    // No response at all: a network/transport failure is transient.
    return transientBackoff(failureCount)
  }
  if (!data) return TASK_POLL_INTERVAL_MS
  if (TASK_POLL_ACTIVE_STATUSES.has(data.current_status)) return TASK_POLL_INTERVAL_MS
  // A terminal status stops the poll; an unrecognised payload fails closed too.
  return false
}
