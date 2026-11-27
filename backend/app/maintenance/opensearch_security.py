"""Remove the OpenSearch demo users through the Security API (SEC-HARD-06).

The wrapper image (``deploy/k8s-images/stateful/opensearch``) ships an
admin-only ``internal_users.yml``, so a **fresh** security index can never
contain the six demo users. The index itself lives on the ``opensearch_data``
volume (Compose) or PVC (Kubernetes) and survives an image change, so an
**upgraded** install keeps whatever its old image wrote. This module is the one
implementation both install paths call on every start: ``backend/start.sh``
runs it as ``python -m app.maintenance remove-opensearch-demo-users`` in
Compose, and the Helm hook Job runs the same command after install/upgrade.

Five of the six names are removable. ``kibanaserver`` is ``reserved: true`` in
the demo configuration: every mutating Security-API verb answers
``403 Resource 'kibanaserver' is reserved.`` and ``securityadmin.sh`` cannot be
used because it speaks TLS while the stack runs
``plugins.security.ssl.http.enabled=false``. That user is therefore reported as
``reserved`` (a known, non-failing outcome) and, when it still answers with its
demo password, additionally as ``exposed`` with the one-time volume reset
printed by :func:`format_report`. See ``docs/DEPLOYMENT.md``.

The run reuses the credentials the backend already holds — ``OPENSEARCH_URL``,
``OPENSEARCH_USERNAME`` and ``OPENSEARCH_PASSWORD`` — so no new secret and no
new network path exists. The report carries user names and HTTP status codes
only; neither the password nor an authenticated URL is ever logged.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

logger = logging.getLogger(__name__)

DEMO_USERS = (
    "readall",
    "kibanaro",
    "anomalyadmin",
    "logstash",
    "snapshotrestore",
    "kibanaserver",
)
"""The six known-password users of the demo security configuration.

Both install paths remove them because the security index persists across image
changes: the image alone fixes a fresh volume, never an upgraded one.
"""

# A delete that cannot reach the cluster is retried a bounded number of times so
# a slow cluster start does not hang the caller, and an exhausted retry still
# produces a report entry instead of raising into the start script.
DEFAULT_ATTEMPTS = 5
DEFAULT_DELAY_SECONDS = 2.0

_RESERVED_MARKER = "is reserved"


def _is_reserved(response: httpx.Response) -> bool:
    """True when a 403 names the demo-configuration reservation of a user.

    The Security API answers ``{"status":"FORBIDDEN","message":"Resource
    '<name>' is reserved."}`` for a reserved user; any other 403 is a failure
    the operator must see. The body is parsed defensively — a non-JSON 403 is
    never treated as the known outcome.
    """
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001 - a non-JSON body is simply not the marker
        return False
    return isinstance(payload, dict) and _RESERVED_MARKER in str(
        payload.get("message", "")
    )


# A provisional answer can arrive while the cluster is still settling (the
# security plugin initialising, a cluster write block, a load-shedding proxy).
# The Job is a release hook with backoffLimit 0, so a second whole-run attempt
# never happens; the verb retries these itself. Every request this module sends
# (the six DELETEs and the GET probe) is idempotent, so repeating it is safe.
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


async def _request_with_retries(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    username: str,
    password: str,
    attempts: int,
    delay_seconds: float,
) -> httpx.Response:
    """Send one request, retrying transport errors and provisional statuses.

    Transport errors and the provisional HTTP answers in
    ``_RETRYABLE_STATUS_CODES`` are retried up to ``attempts`` times. A
    retryable status that is still the answer after the last attempt is
    RETURNED (not raised), so the caller classifies it exactly as before: a
    report entry and exit code 2. The URL carries no userinfo and the auth
    tuple is never logged, so a retry can never leak the credential.
    """
    bounded_attempts = max(1, attempts)
    last_response: httpx.Response | None = None
    last_error: Exception | None = None
    for attempt in range(bounded_attempts):
        try:
            response = await client.request(
                method, url, auth=(username, password), timeout=10.0
            )
        except httpx.HTTPError as exc:  # connection/timeout/transport
            last_error = exc
        else:
            if response.status_code not in _RETRYABLE_STATUS_CODES:
                return response
            last_response, last_error = response, None
        if attempt < bounded_attempts - 1:
            await asyncio.sleep(delay_seconds)
    if last_response is not None:
        return last_response
    assert last_error is not None  # bounded_attempts >= 1 guarantees one try
    raise last_error


async def remove_demo_users(
    base_url: str,
    username: str,
    password: str,
    *,
    client: httpx.AsyncClient | None = None,
    attempts: int = DEFAULT_ATTEMPTS,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
) -> dict:
    """Delete the six demo users and report what happened, never raising.

    ``200`` counts as ``removed`` and ``404`` as ``absent`` — a second run is
    therefore an idempotent success. A ``403`` naming the demo-configuration
    reservation is ``reserved``; every other status (including a plain 403) is
    ``failed`` with its status code. A name that is neither removed nor absent
    is probed once with its own demo password (the name itself): a ``200`` means
    the credential still works and the name lands in ``exposed``.

    ``ok`` is true when no delete failed. A reserved (and therefore exposed)
    user does not fail the run: the cleanup itself worked, and the exposure is
    reported through ``exposed`` and :func:`format_report`, not the exit code.
    """
    report: dict = {
        "ok": True,
        "removed": [],
        "absent": [],
        "reserved": [],
        "exposed": [],
        "failed": [],
    }
    normalized = base_url.rstrip("/")
    owns_client = client is None
    api = client if client is not None else httpx.AsyncClient()

    try:
        probe_names: list[str] = []
        for name in DEMO_USERS:
            try:
                response = await _request_with_retries(
                    api,
                    "DELETE",
                    f"{normalized}/_plugins/_security/api/internalusers/{name}",
                    username=username,
                    password=password,
                    attempts=attempts,
                    delay_seconds=delay_seconds,
                )
            except httpx.HTTPError as exc:
                # The exception type only: a message can carry the URL.
                report["failed"].append(f"{name} ({type(exc).__name__})")
                probe_names.append(name)
                continue

            if response.status_code == 200:
                report["removed"].append(name)
            elif response.status_code == 404:
                report["absent"].append(name)
            elif response.status_code == 403 and _is_reserved(response):
                report["reserved"].append(name)
                probe_names.append(name)
            else:
                report["failed"].append(f"{name} (HTTP {response.status_code})")
                probe_names.append(name)

        # The probe answers one question: does the well-known demo password
        # still authenticate? Only names the delete could not settle are
        # checked, and the probe never targets admin.
        for name in probe_names:
            try:
                response = await _request_with_retries(
                    api,
                    "GET",
                    f"{normalized}/",
                    username=name,
                    password=name,
                    attempts=attempts,
                    delay_seconds=delay_seconds,
                )
            except httpx.HTTPError:
                continue
            if response.status_code == 200:
                report["exposed"].append(name)
    finally:
        if owns_client:
            await api.aclose()

    report["ok"] = not report["failed"]
    return report


def format_report(report: dict) -> str:
    """Render the operator report: counts, user names, and the residual warning."""
    summary = (
        "OpenSearch demo users: "
        f"{len(report['removed'])} removed, "
        f"{len(report['absent'])} absent, "
        f"{len(report['reserved'])} reserved, "
        f"{len(report['failed'])} failed"
    )
    details = []
    for key in ("removed", "reserved", "failed"):
        if report[key]:
            details.append(f"{key}: {', '.join(report[key])}")
    line = summary
    if details:
        line += " (" + "; ".join(details) + ")"
    if report["exposed"]:
        line += (
            "\nWARNING: "
            + ", ".join(report["exposed"])
            + " still answer with the demo password and cannot be removed"
            " through the API (reserved). One-time fix: remove the"
            " opensearch_data volume (k3s: the PVC) and reindex."
        )
    return line
