"""AQL REST API router.

Provides the four AQL routes: ``POST /aql/objects`` (paginated query results),
``POST /aql/groups`` (the query plus five aggregation parameters),
``POST /aql/aggregate`` (one AGGREGATE statement) and ``POST /aql/suggest``
(autocomplete). Every internal route selects its answer by the parse root of a
successfully parsed statement: the query form reaches the list path, the
statement form reaches the aggregation path, and a statement sent to the wrong
route answers ``WRONG_STATEMENT_FORM`` instead of being coerced.

See Phase 191 decisions D-01 through D-08 in 191-CONTEXT.md, Phase 329
D-01..D-09 for the aggregation contract and Phase 341 D-06..D-09/D-16 for the
statement form.
"""
import asyncio
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_db, is_statement_timeout_error
from app.schemas.crud import (
    AQLAggregateRequest,
    AQLGroupRequest,
    AQLQuery,
    AQLResponse,
    AQLSuggestRequest,
    AQLSuggestResponse,
    ObjectGroupResponse,
    ObjectResponse,
)
from app.schemas.auth import UserResponse
from app.services.auth_service import require_permission
from app.services.classification_service import attach_classifications
from app.aql.aggregate import transform_aggregate
from app.aql.compiler import execute_aql, resolve_aql_scope
from app.aql.errors import AQLParseError, AQLValidationError
from app.aql.root import classify_statement
from app.aql.suggest import get_suggestions
from app.services.object_group_service import group_objects
from app.services.sort_utils import SortValidationError


router = APIRouter(prefix="/aql", tags=["aql"])


@asynccontextmanager
async def _aggregation_bounds(db: AsyncSession):
    """Arm and translate the two aggregation bounds for one request.

    Three facts decide the shape:

    - ``SET LOCAL statement_timeout`` is issued as the request's **first**
      statement after auth. ``require_permission`` validates the JWT only (it
      takes no database session), so this statement opens the request
      transaction on the aggregation route's own connection — no pool checkout
      before the auth dependency resolves (the 335 hold-and-wait lesson). It
      covers ``resolve_aql_scope`` and every ``group_objects`` statement; the
      aggregation is read-only, so one ``SET LOCAL`` per request is enough and
      nothing commits it away.
    - A Postgres cancel is an OUTER ``DBAPIError`` whose ``sqlstate`` is
      ``None``; ``is_statement_timeout_error`` walks the chain. The route owns
      the translation — the exception middleware maps no SQLSTATE 57014 and
      would answer a 500 — and it answers 422 ``QUERY_TIMEOUT`` with
      ``source: statement_timeout``. No further DB work follows a cancel: the
      transaction is aborted.
    - ``asyncio.timeout`` bounds the Python time between statements (the OR
      walker spends time outside SQL). The context-manager object is kept so
      ``expired()`` can tell this request's wall clock from an inner
      ``TimeoutError`` — on Python 3.11+ the builtin, ``asyncio.TimeoutError``
      and ``socket.timeout`` are one class — which is re-raised untouched. An
      expired one answers the same envelope with ``source: wall_clock``.
    """
    timeout = asyncio.timeout(settings.aql_execution_timeout)
    try:
        async with timeout:
            await db.execute(
                text(
                    "SET LOCAL statement_timeout = "
                    f"{int(settings.aql_statement_timeout)}"
                )
            )
            yield
    except DBAPIError as exc:
        if is_statement_timeout_error(exc):
            raise HTTPException(
                status_code=422,
                detail={
                    "error": {
                        "code": "QUERY_TIMEOUT",
                        "message": (
                            "The aggregation did not finish within the "
                            "statement timeout"
                        ),
                        "source": "statement_timeout",
                    }
                },
            ) from exc
        raise
    except TimeoutError:
        if not timeout.expired():
            # An inner timeout, not this request's wall clock: propagate it
            # untouched (the middleware's 500 is the honest answer).
            raise
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "QUERY_TIMEOUT",
                    "message": (
                        "The aggregation did not finish within the execution "
                        "limit"
                    ),
                    "source": "wall_clock",
                }
            },
        ) from None


@router.post("/objects", response_model=AQLResponse, status_code=status.HTTP_200_OK)
async def execute_aql_query(
    query: AQLQuery,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "read")),
):
    """Execute an AQL query and return paginated object results.

    AQL is a read surface over objects, so it asks for the same type-level
    ``objects:read`` the REST object read routes ask for (317-04 D-06). The
    gate replaces the bare ``get_current_user`` dependency, so an
    authenticated principal without the grant is refused before the query is
    compiled.

    Accepts a JSON body with:
    - qlQuery: the AQL query string
    - page: 1-based page number (default 1)
    - pageSize: results per page (default 100, max 500)

    Error handling:
    - AQLParseError → 422 with PARSE_ERROR code, line, column (D-02)
    - AQLValidationError → 422 with VALIDATION_ERROR code (D-03)
    """
    # Execute query
    user_role = "admin" if current_user.is_superuser else "user"
    skip = (query.page - 1) * query.pageSize

    try:
        # D-09: the parse root decides. Only a successfully parsed AGGREGATE
        # statement triggers the route hint; a typo keeps the parse error.
        kind, tree = classify_statement(query.qlQuery, preferred="query")
        if kind == "aggregate":
            raise HTTPException(
                status_code=422,
                detail={
                    "error": {
                        "code": "WRONG_STATEMENT_FORM",
                        "message": (
                            "This is an AGGREGATE statement; "
                            "send it to POST /aql/aggregate"
                        ),
                    }
                },
            )
        items, total = await execute_aql(
            db,
            aql_string=query.qlQuery,
            skip=skip,
            limit=query.pageSize,
            user_role=user_role,
            user_id=str(current_user.id),
            is_superuser=current_user.is_superuser,
            tree=tree,
        )
    except AQLParseError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "PARSE_ERROR",
                    "message": str(e),
                    "line": e.line,
                    "column": e.column,
                }
            },
        )
    except AQLValidationError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": str(e),
                }
            },
        )
    except ValueError as e:
        # Backstop (317-04 Task 4): the filter layer raises ValueError for an
        # operator its type dispatch does not implement. A grammatically valid
        # query must answer the same 422 shape, never a 500 — so a future
        # operator added to the grammar before the filter layer learns it is a
        # validation error, not a crash.
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": str(e),
                }
            },
        )

    # D-07: the AQL producer returns the same object shape as the REST list —
    # labels are attached to ORM rows (fast path) or cached dicts (slow path)
    # before the response model validates them.
    await attach_classifications(db, "object", list(items))
    return AQLResponse(
        items=[ObjectResponse.model_validate(item) for item in items],
        total=total,
        page=query.page,
        page_size=query.pageSize,
    )


@router.post("/groups", response_model=ObjectGroupResponse, status_code=status.HTTP_200_OK)
async def execute_aql_groups(
    body: AQLGroupRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "read")),
):
    """Aggregate an AQL query's result set — counts, buckets, histograms, metrics.

    The AQL grammar keeps no ``GROUP BY`` (D-03): the query compiles into the
    scope the one aggregation service understands, and the aggregation
    parameters ride the request body beside ``qlQuery``. A structural ``OR``
    anywhere in the query is grouped through the same materialised PK set
    ``/aql/objects`` uses, so the bucket totals equal that route's ``total`` for
    the same query.

    ``ORDER BY`` does not affect the bucket order — the aggregation contract's
    order wins — but an invalid key is still rejected, so the sort validation is
    never skipped.

    Error handling (the envelope is unchanged, D-03):
    - AQLParseError → 422 with PARSE_ERROR, line, column
    - AQLValidationError → 422 with VALIDATION_ERROR
    - a rejected group/metric token (``SortValidationError``/``GroupValidationError``)
      → 422 with VALIDATION_ERROR whose message is the same text the REST route
      puts in ``detail``
    """
    try:
        # D-09: the same root check as /aql/objects. An aggregate statement is
        # answered with the hint instead of reaching the aggregation service.
        kind, tree = classify_statement(body.qlQuery, preferred="query")
        if kind == "aggregate":
            raise HTTPException(
                status_code=422,
                detail={
                    "error": {
                        "code": "WRONG_STATEMENT_FORM",
                        "message": (
                            "This is an AGGREGATE statement; "
                            "send it to POST /aql/aggregate"
                        ),
                    }
                },
            )
        async with _aggregation_bounds(db):
            scope = await resolve_aql_scope(
                db,
                body.qlQuery,
                user_id=str(current_user.id),
                is_superuser=current_user.is_superuser,
                tree=tree,
            )
            # ``scope.role_ids`` travels with the scope, so this request resolves the
            # caller's roles exactly once: the resolver above already needed them,
            # and the service's ``role_ids is None`` fallback stays for the REST and
            # GraphQL callers, which have no resolver of their own.
            return await group_objects(
                db,
                group_by=body.groupBy,
                date_unit=body.dateUnit,
                metrics=body.metrics,
                metric_attribute_id=body.metricAttributeId,
                bucket_cap=body.bucketCap,
                filter_tree=scope.filter_tree,
                object_type_id=scope.object_type_id,
                object_type_ids=scope.object_type_ids,
                candidate_object_type_ids=scope.candidate_object_type_ids,
                pk_filter=scope.pk_filter,
                user_id=str(current_user.id),
                is_superuser=current_user.is_superuser,
                role_ids=scope.role_ids,
            )
    except AQLParseError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "PARSE_ERROR",
                    "message": str(e),
                    "line": e.line,
                    "column": e.column,
                }
            },
        )
    except AQLValidationError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": str(e),
                }
            },
        )
    except (SortValidationError, ValueError) as e:
        # The group/metric layer raises ValueError subclasses (a
        # GroupValidationError is a ValueError) whose text is exactly what the
        # REST group route puts in ``detail``; the bare ValueError backstop for
        # an unimplemented filter operator stays the last branch.
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": str(e),
                }
            },
        )


@router.post("/aggregate", response_model=ObjectGroupResponse, status_code=status.HTTP_200_OK)
async def execute_aql_aggregate(
    body: AQLAggregateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "read")),
):
    """Run one AGGREGATE statement through the one aggregation seam.

    The statement parses under its own start and compiles into exactly the
    arguments ``/aql/groups`` hands ``group_objects``: metrics, the one metric
    attribute name, the group key, the date unit and the synthetic query scope
    tree for its ``WHERE`` clause. Nothing is resolved and no SQL is built on
    the route — ``resolve_aql_scope`` and ``group_objects`` own names, record
    DENY and SQL, so the statement inherits the 329 contract unchanged.

    ``bucketCap`` is transport, not statement text: it bounds how many buckets
    come back, never what is aggregated.

    The root type decides the answer (D-09): a valid query sent here answers
    ``WRONG_STATEMENT_FORM`` naming ``POST /aql/objects``; a typo stays a
    ``PARSE_ERROR`` with line and column.
    """
    try:
        kind, tree = classify_statement(body.statement, preferred="aggregate")
        if kind == "query":
            raise HTTPException(
                status_code=422,
                detail={
                    "error": {
                        "code": "WRONG_STATEMENT_FORM",
                        "message": "This is a query; send it to POST /aql/objects",
                    }
                },
            )

        statement = transform_aggregate(tree)
        async with _aggregation_bounds(db):
            scope = await resolve_aql_scope(
                db,
                body.statement,
                user_id=str(current_user.id),
                is_superuser=current_user.is_superuser,
                tree=statement.scope_tree,
            )
            return await group_objects(
                db,
                group_by=statement.group_by,
                date_unit=statement.date_unit,
                # The service resolves the raw token; passing the typed attribute
                # name makes every rejection quote the caller's own text (D-05).
                metrics=statement.metrics or None,
                metric_attribute_id=statement.metric_attribute,
                bucket_cap=body.bucketCap,
                filter_tree=scope.filter_tree,
                object_type_id=scope.object_type_id,
                object_type_ids=scope.object_type_ids,
                candidate_object_type_ids=scope.candidate_object_type_ids,
                pk_filter=scope.pk_filter,
                user_id=str(current_user.id),
                is_superuser=current_user.is_superuser,
                role_ids=scope.role_ids,
            )
    except AQLParseError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "PARSE_ERROR",
                    "message": str(e),
                    "line": e.line,
                    "column": e.column,
                }
            },
        )
    except AQLValidationError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": str(e),
                }
            },
        )
    except (SortValidationError, ValueError) as e:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": str(e),
                }
            },
        )


@router.post("/suggest", response_model=AQLSuggestResponse, status_code=status.HTTP_200_OK)
async def suggest_aql(
    query: AQLSuggestRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "read")),
):
    """Return classified next-token autocomplete suggestions for a partial AQL query.

    Advisory-only, but it still reads object-type and attribute names, so the
    same ``objects:read`` gate as ``/aql/objects`` applies (317-04 D-06).

    Read-only and advisory-only (D-03): a structurally-invalid pre-cursor
    prefix returns an empty `suggestions` list, never a 422 parse error.
    Sits behind the existing global 200/min rate limiter with no exemption
    and no dedicated override (D-02/AC-10).
    """
    suggestions = await get_suggestions(
        db,
        ql_query=query.qlQuery,
        cursor_pos=query.cursorPos,
        user_id=current_user.id,
        is_superuser=current_user.is_superuser,
    )
    return AQLSuggestResponse(suggestions=suggestions)
