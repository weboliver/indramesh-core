"""Fail-closed maintenance CLI: ``python -m app.maintenance <command>``.

Commands (bounded; there is no ``--all``/``--flush``/namespace override):

* ``clear-queue``  — clear ARQ queue membership and job/state keys only, then
  mark the Tasks orphaned by that clear (non-permanent PENDING/RUNNING) FAILED.
* ``purge-cache``  — purge the fixed cache/tag/public namespaces only.
* ``cleanup-legacy-translations`` — remove ONLY the retired Core AI-translation
  queue jobs (by deserialized ARQ function name) and the exact old status key
  families; unrelated jobs and protected keys survive.
* ``cutover``      — the ordered queue-clear then cache-purge sequence.
* ``revalidate-saved-queries`` — read-only, DB-only: list every stored saved
  query the Phase-312 GraphQL limits would now reject (``--json`` for the JSON
  document). Exit codes: ``0`` clean, ``1`` at least one breach, ``2`` the run
  itself failed. Redis is deliberately not initialised for this verb.
* ``rotate-fernet-key`` — re-encrypt every stored versioned ciphertext the
  previous key still protects under ``FERNET_KEY``, then prove in a fresh
  session that ``FERNET_KEY`` alone reads every stored value. ``--check``
  verifies only and writes nothing. Exit codes: ``0`` safe (the old key can be
  removed), ``1`` not safe, ``2`` the run itself failed. Redis is deliberately
  not initialised for this verb.
* ``repair-search-indexes`` — compare every ``objects_<schema_id>`` index
  mapping with the mapping the persisted ObjectType definitions imply and
  report the schemas that diverge. A dry run by default; ``--apply`` deletes,
  recreates and reindexes ONLY the diverging schemas (``--json`` for the JSON
  document). Exit codes: ``0`` clean, ``1`` divergence found in a dry run (or a
  rebuild completed with warnings), ``2`` the run itself failed. Redis is
  deliberately not initialised for this verb, and search serves no hits for a
  schema while its index is rebuilt.
* ``check-consistency`` — inventory the registered consistency categories
  (orphaned record permissions today) and report what a repair would delete. A
  dry run by default; ``--apply`` deletes the candidates of every applicable
  category that no safety brake refused (``--json`` for the JSON document). Exit
  codes: ``0`` clean, ``1`` findings (or an applicable category refused or
  unreadable), ``2`` the run itself failed. Redis is deliberately not
  initialised for this verb.
* ``purge-outbox`` — delete ``DONE`` ``index_outbox`` rows older than the
  ``index.outbox_retention_days`` setting in bounded batches. A dry run by
  default; ``--apply`` deletes (``--json`` for the JSON document). ``FAILED``
  rows and rows still owed an index write are never deleted. Exit codes: ``0``
  a completed ``--apply`` run or a dry run with nothing to delete, ``1`` a dry
  run found candidates, ``2`` the run itself failed. Redis is deliberately not
  initialised for this verb.
* ``remove-opensearch-demo-users`` — delete the six known-password users of the
  OpenSearch demo security configuration through the Security API. The five
  non-reserved users are removed, a 404 counts as success (idempotent) and the
  reserved ``kibanaserver`` is reported as ``reserved``/``exposed`` with the
  one-time volume-reset warning; that outcome is not a failure. It is OPT-IN:
  only ``OPENSEARCH_DEMO_CLEANUP=enabled`` deletes anything (the bundled Compose
  stack and the Helm hook Job set it); every other value reports a skip, because
  nothing about ``OPENSEARCH_URL`` proves the target is this stack's own
  OpenSearch. Exit codes: ``0`` the run worked (whatever the users' state, a
  skip included), ``2`` the run itself failed. Redis and the database are
  deliberately not initialised for this verb.

Any Redis error propagates to a non-zero exit code and no success record is
logged, so a partial or interrupted run can never look like a successful
cut-over. Completion and failure are structured ``app`` records (D-10), not
``print`` output — the operator table of ``revalidate-saved-queries`` is the
one deliberate exception, because its whole output IS the report.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os

from app.env_reader import read_positive_int_env

# 331.4 IN-02 / Phase 335 D-09: app.db builds the one engine of every process that
# imports it — this one included, and already at the import below (app.db.redis
# imports the package). The request-side wait must not reach maintenance/cut-over:
# a clear-queue or a role deploy that waits for a connection must keep waiting.
# Only this entrypoint, the worker and the request path are pinned; every other
# importer of app.db inherits DB_POOL_TIMEOUT.
os.environ["DB_POOL_TIMEOUT"] = str(
    read_positive_int_env("MAINTENANCE_DB_POOL_TIMEOUT", 30)
)

from app.db.redis import close_redis, get_redis, init_redis
from app.logging import configure_logging
from app.maintenance import cutover

logger = logging.getLogger(__name__)

REVALIDATE_COMMAND = "revalidate-saved-queries"
"""The one DB-only, Redis-free verb (D-15/D-16)."""

REVALIDATE_FAILURE_EXIT_CODE = 2
"""``revalidate-saved-queries``' own failure code: distinct from a violation (1).

The historical cut-over verbs keep their fail-closed ``0``/``1`` contract
(``test_logging_canary`` pins it); only this read-only operator tool separates
"violations found" from "the tool itself failed".
"""

ROTATE_COMMAND = "rotate-fernet-key"
"""The Fernet key-rotation verb (SEC313-69)."""

ROTATE_FAILURE_EXIT_CODE = 2
"""``rotate-fernet-key``' failure code: ``1`` means "not safe", not "broken"."""

SEARCH_INDEX_REPAIR_COMMAND = "repair-search-indexes"
"""The search index repair verb (REV-01/D-01)."""

REPAIR_FAILURE_EXIT_CODE = 2
"""``repair-search-indexes``' failure code: ``1`` means "divergence found"."""

CONSISTENCY_COMMAND = "check-consistency"
"""The data-consistency sweep verb (CONS-01)."""

CONSISTENCY_FAILURE_EXIT_CODE = 2
"""``check-consistency``' failure code: ``1`` means "findings", not "broken"."""

PURGE_OUTBOX_COMMAND = "purge-outbox"
"""The outbox retention verb (PERF-FIX-01)."""

PURGE_OUTBOX_FAILURE_EXIT_CODE = 2
"""``purge-outbox``' failure code: ``1`` means "a dry run found candidates"."""

REMOVE_DEMO_USERS_COMMAND = "remove-opensearch-demo-users"
"""The OpenSearch demo-user cleanup verb (SEC-HARD-06)."""

REMOVE_DEMO_USERS_FAILURE_EXIT_CODE = 2
"""``remove-opensearch-demo-users``' failure code.

A reserved (and therefore exposed) demo user is a reported outcome, not a
failure: the run worked, so it keeps exit code 0.
"""

OPENSEARCH_DEMO_CLEANUP_ENV = "OPENSEARCH_DEMO_CLEANUP"
"""The opt-in switch for the destructive demo-user cleanup (SEC-HARD-06).

The verb deletes five fixed names with the cluster-admin credential the backend
holds, and ``OPENSEARCH_URL`` is an operator-settable variable that may point at
a managed or shared cluster. Only the bundled install paths
(``docker-compose.yml`` and the Helm hook Job) set this variable, so a cluster
that never shipped the demo security file is never modified.
"""

OPENSEARCH_DEMO_CLEANUP_ENABLED = "enabled"
"""The one value that runs the cleanup; unset or anything else skips it."""

COMMANDS = (
    "clear-queue",
    "purge-cache",
    "cleanup-legacy-translations",
    "cutover",
    REVALIDATE_COMMAND,
    ROTATE_COMMAND,
    SEARCH_INDEX_REPAIR_COMMAND,
    CONSISTENCY_COMMAND,
    PURGE_OUTBOX_COMMAND,
    REMOVE_DEMO_USERS_COMMAND,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.maintenance",
        description="Bounded D-10 maintenance cut-over steps (fail-closed).",
    )
    parser.add_argument(
        "command",
        choices=COMMANDS,
        help="bounded maintenance step to run",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "emit the report as JSON (read by revalidate-saved-queries, "
            "repair-search-indexes, check-consistency and purge-outbox)"
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify only, no writes (read by rotate-fernet-key only)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help=(
            "rebuild the diverging schema indices / delete the consistency "
            "candidates / delete the expired outbox rows; without it the run "
            "only reports"
        ),
    )
    return parser


async def _fail_orphaned_tasks() -> int:
    from app.db import async_session_maker, engine

    try:
        async with async_session_maker() as session:
            return await cutover.fail_orphaned_tasks(session)
    finally:
        await engine.dispose()


async def _revalidate_saved_queries(*, as_json: bool) -> dict:
    """Run the read-only revalidation verb without touching Redis (D-15/D-16).

    A DB-only operator tool must run in a DB-only context, so this path skips
    the ``init_redis()``/``close_redis()`` pair of ``_run``. The session opens,
    reads and prints; nothing is written and no cache is invalidated.
    """
    from app.db import async_session_maker, engine
    from app.maintenance import revalidate

    try:
        async with async_session_maker() as session:
            reports = await revalidate.revalidate_saved_queries(session)
    finally:
        await engine.dispose()

    logger.info(
        "saved-query revalidation report",
        extra={
            "command": "revalidate-saved-queries",
            "report_text": (
                revalidate.format_report_json(reports)
                if as_json
                else revalidate.format_report(reports)
            ),
        },
    )
    return revalidate.build_report(reports)


async def _rotate_fernet_key(*, check: bool) -> dict:
    """Run the Fernet rotation verb without touching Redis (SEC313-69).

    DB-only like ``revalidate-saved-queries``: the pass reads and writes raw
    ciphertext, prints its operator report and returns the report carrying the
    exit code. No ``init_redis()``/``close_redis()`` pair — a maintenance run
    must not depend on the cache.
    """
    from app.db import async_session_maker, engine
    from app.maintenance import fernet_rotation

    try:
        report = await fernet_rotation.run_rotation(async_session_maker, check=check)
    finally:
        await engine.dispose()
    logger.info(
        "fernet rotation report",
        extra={
            "command": "rotate-fernet-key",
            "report_text": fernet_rotation.format_report(report),
        },
    )
    return report


async def _repair_search_indexes(*, apply: bool, as_json: bool) -> dict:
    """Run the search index repair verb without touching Redis (REV-01/D-01).

    Deliberately DB + search-backend only, like the other operator verbs: a
    maintenance run must not depend on the cache. The pass reports its own exit
    code and never raises a repair failure into the dispatcher.
    """
    from app.db import async_session_maker, engine
    from app.db.opensearch import close_opensearch, init_opensearch
    from app.maintenance import search_index_repair

    # The verb runs outside the application lifespan, so nothing has opened the
    # search client yet: without this, get_opensearch() raised "OpenSearch not
    # initialized" and every run ended with exit code 2 (release 1.0.1 manual
    # acceptance, MT-01). An unreachable search backend still fails the run.
    try:
        await init_opensearch()
        report = await search_index_repair.run_repair(async_session_maker, apply=apply)
    finally:
        await close_opensearch()
        await engine.dispose()
    logger.info(
        "search index repair report",
        extra={
            "command": SEARCH_INDEX_REPAIR_COMMAND,
            "report_text": (
                search_index_repair.format_report_json(report)
                if as_json
                else search_index_repair.format_report(report)
            ),
        },
    )
    return report


async def _check_consistency(*, apply: bool, as_json: bool) -> dict:
    """Run the data-consistency sweep without touching Redis (CONS-01).

    Deliberately DB + search-backend only, like the other operator verbs. An
    unreachable search cluster must make the index category ``unreadable``, not
    fail the whole run, so opening the client is its own nested try — the run
    itself then reports that category as unreadable and the rest still run.
    """
    from app.db import async_session_maker, engine
    from app.db.opensearch import close_opensearch, init_opensearch
    from app.maintenance import consistency

    try:
        try:
            await init_opensearch()
        except Exception:
            logger.warning(
                "consistency sweep: search client unavailable",
                extra={"command": CONSISTENCY_COMMAND},
            )
        report = await consistency.run_consistency(async_session_maker, apply=apply)
    finally:
        await close_opensearch()
        await engine.dispose()
    logger.info(
        "consistency check report",
        extra={
            "command": CONSISTENCY_COMMAND,
            "report_text": (
                consistency.format_report_json(report)
                if as_json
                else consistency.format_report(report)
            ),
        },
    )
    return report


async def _run_purge_outbox(*, apply: bool, as_json: bool) -> dict:
    """Run the outbox retention purge without touching Redis (PERF-FIX-01).

    DB-only like the other operator verbs: a maintenance run must not depend on
    the cache. The exit contract separates the three outcomes a release step
    needs — ``0`` for every completed ``--apply`` run (whatever it deleted,
    including nothing) and for a dry run with nothing to delete, ``1`` when a
    dry run found candidates, ``2`` (raised into the dispatcher) when the run
    itself failed. Dry run is the default; ``--apply`` is the only writing form.
    """
    from app.db import async_session_maker, engine
    from app.services.index_outbox_purge import purge_done_entries
    from app.services.index_outbox_settings import resolve_retention_days

    try:
        async with async_session_maker() as session:
            retention_days = await resolve_retention_days(session)
            report = await purge_done_entries(
                session, retention_days=retention_days, apply=apply
            )
    finally:
        await engine.dispose()

    payload = report.as_dict()
    payload["ok"] = True
    payload["exit_code"] = 0 if apply or not report.candidates else 1
    logger.info(
        "outbox purge report",
        extra={
            "command": PURGE_OUTBOX_COMMAND,
            "report_text": (
                json.dumps(payload)
                if as_json
                else (
                    f"Outbox purge ({'--apply' if apply else 'dry run'}): "
                    f"{report.candidates} candidate(s) older than "
                    f"{report.retention_days} day(s), {report.deleted} deleted; "
                    "oldest remaining processed_at: "
                    f"{report.oldest_remaining or 'none'}"
                )
            ),
        },
    )
    return payload


async def _remove_opensearch_demo_users(*, as_json: bool) -> dict:
    """Run the OpenSearch demo-user cleanup without touching Redis or the DB.

    Deliberately search-backend only, like the other operator verbs, and the one
    verb both install paths call: ``backend/start.sh`` in Compose and the Helm
    hook Job in Kubernetes. The URL and credentials are read from the process
    environment at call time (the backend already holds them), so no new secret
    exists; the report carries user names and status codes only.

    SEC-HARD-06 (WR-04): the run is OPT-IN. ``OPENSEARCH_DEMO_CLEANUP=enabled``
    is set only by the two bundled paths (``docker-compose.yml`` and the Helm
    hook Job). Nothing about ``OPENSEARCH_URL`` proves the target is this
    stack's own OpenSearch — an operator may point it at a managed or shared
    cluster that never shipped the demo security file, where users named
    ``logstash`` or ``readall`` are real — so every other value, an empty one
    and an unset variable included, reports a skip and deletes nothing.
    """
    import os

    from app.maintenance import opensearch_security

    configured = os.getenv(OPENSEARCH_DEMO_CLEANUP_ENV, "").strip().lower()
    if configured != OPENSEARCH_DEMO_CLEANUP_ENABLED:
        report = {
            "ok": True,
            "skipped": True,
            "removed": [],
            "absent": [],
            "reserved": [],
            "exposed": [],
            "failed": [],
            "exit_code": 0,
        }
        logger.info(
            "opensearch demo user cleanup skipped",
            extra={
                "command": REMOVE_DEMO_USERS_COMMAND,
                "report_text": (
                    json.dumps(report)
                    if as_json
                    else (
                        "OpenSearch demo users: skipped — "
                        f"{OPENSEARCH_DEMO_CLEANUP_ENV} is not "
                        f"'{OPENSEARCH_DEMO_CLEANUP_ENABLED}', so the target is "
                        "not known to be this stack's bundled OpenSearch. Set "
                        f"{OPENSEARCH_DEMO_CLEANUP_ENV}="
                        f"{OPENSEARCH_DEMO_CLEANUP_ENABLED} only when "
                        "OPENSEARCH_URL points at the OpenSearch this stack owns."
                    )
                ),
            },
        )
        return report

    report = await opensearch_security.remove_demo_users(
        os.getenv("OPENSEARCH_URL", "http://opensearch:9200"),
        os.getenv("OPENSEARCH_USERNAME", "admin"),
        os.getenv("OPENSEARCH_PASSWORD", ""),
    )
    report["exit_code"] = 0 if report["ok"] else REMOVE_DEMO_USERS_FAILURE_EXIT_CODE
    logger.info(
        "opensearch demo user cleanup report",
        extra={
            "command": REMOVE_DEMO_USERS_COMMAND,
            "report_text": (
                json.dumps(report)
                if as_json
                else opensearch_security.format_report(report)
            ),
        },
    )
    return report


async def _run(
    command: str,
    *,
    as_json: bool = False,
    check: bool = False,
    apply: bool = False,
) -> dict:
    if command == CONSISTENCY_COMMAND:
        return await _check_consistency(apply=apply, as_json=as_json)
    if command == PURGE_OUTBOX_COMMAND:
        return await _run_purge_outbox(apply=apply, as_json=as_json)
    if command == REMOVE_DEMO_USERS_COMMAND:
        return await _remove_opensearch_demo_users(as_json=as_json)
    if command == SEARCH_INDEX_REPAIR_COMMAND:
        return await _repair_search_indexes(apply=apply, as_json=as_json)
    if command == ROTATE_COMMAND:
        return await _rotate_fernet_key(check=check)
    if command == REVALIDATE_COMMAND:
        return await _revalidate_saved_queries(as_json=as_json)
    await init_redis()
    try:
        redis = await get_redis()
        if command == "clear-queue":
            cleared = await cutover.clear_queue_state(redis)
            failed = await _fail_orphaned_tasks()
            return {"ok": True, "clear_queue": cleared, "failed_tasks": failed}
        if command == "purge-cache":
            return {"ok": True, "purge_cache": await cutover.purge_caches(redis)}
        if command == "cleanup-legacy-translations":
            return await cutover.cleanup_legacy_translations(redis)
        report = await cutover.run_cutover(redis)
        report["steps"]["failed_tasks"] = await _fail_orphaned_tasks()
        return report
    finally:
        await close_redis()


def main(argv: list[str] | None = None) -> int:
    configure_logging("maintenance")
    args = build_parser().parse_args(argv)
    if args.command == ROTATE_COMMAND:
        failure_code = ROTATE_FAILURE_EXIT_CODE
    elif args.command == REVALIDATE_COMMAND:
        failure_code = REVALIDATE_FAILURE_EXIT_CODE
    elif args.command == SEARCH_INDEX_REPAIR_COMMAND:
        failure_code = REPAIR_FAILURE_EXIT_CODE
    elif args.command == CONSISTENCY_COMMAND:
        failure_code = CONSISTENCY_FAILURE_EXIT_CODE
    elif args.command == PURGE_OUTBOX_COMMAND:
        failure_code = PURGE_OUTBOX_FAILURE_EXIT_CODE
    elif args.command == REMOVE_DEMO_USERS_COMMAND:
        failure_code = REMOVE_DEMO_USERS_FAILURE_EXIT_CODE
    else:
        failure_code = 1
    try:
        if args.command == ROTATE_COMMAND:
            report = asyncio.run(_run(args.command, check=args.check))
        elif args.command == REVALIDATE_COMMAND:
            report = asyncio.run(_run(args.command, as_json=args.json))
        elif args.command == CONSISTENCY_COMMAND:
            report = asyncio.run(
                _run(args.command, as_json=args.json, apply=args.apply)
            )
        elif args.command == PURGE_OUTBOX_COMMAND:
            report = asyncio.run(
                _run(args.command, as_json=args.json, apply=args.apply)
            )
        elif args.command == REMOVE_DEMO_USERS_COMMAND:
            report = asyncio.run(_run(args.command, as_json=args.json))
        elif args.command == SEARCH_INDEX_REPAIR_COMMAND:
            report = asyncio.run(
                _run(args.command, as_json=args.json, apply=args.apply)
            )
        else:
            report = asyncio.run(_run(args.command))
    except Exception:  # maintenance mode fails closed
        logger.error(
            "maintenance command failed",
            extra={"command": args.command},
            exc_info=True,
        )
        return failure_code
    # A reported violation is a completed READ with a non-zero exit code — the
    # command itself worked, so it is logged as an error record carrying the
    # report (the report has no query text; see app.maintenance.revalidate).
    exit_code = report.get("exit_code") or 0
    if report.get("ok") and not exit_code:
        logger.info(
            "maintenance command finished",
            extra={"command": args.command, "report": report},
        )
        return 0
    logger.error(
        "maintenance command finished",
        extra={"command": args.command, "report": report},
    )
    return exit_code or 1


if __name__ == "__main__":
    raise SystemExit(main())
