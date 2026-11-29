import uuid
from typing import List
from fastapi import APIRouter, Depends, HTTPException, status, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.crud import (
    ObjectTypeCreate, ObjectTypeUpdate, ObjectTypeResponse, GraphResponse,
    ContainerDeleteResponse,
)
from app.schemas.auth import UserResponse
from app.services.auth_service import get_current_user, require_permission, require_record_permission
from app.services.value_visibility import assert_container_access
from app.api.pagination import REFERENCE_DEFAULT_LIMIT, MAX_LIMIT
from app.services.object_type_service import (
    create_object_type, list_object_types, get_object_type,
    update_object_type, load_deletable_object_type, ObjectTypeNameConflict,
)
from app.services.container_delete_service import (
    TARGET_OBJECT_TYPE, admit_container_delete, assert_no_ancestor_type_delete,
    assert_scope_not_under_deletion, delete_task_watchable,
)
from app.services.translation_service import SchemaNotMultilingual
from app.services.value_lock_service import ValueLockConflict
from app.services.graph_service import get_object_type_graph

router = APIRouter(prefix="/object-types", tags=["object-types"])


@router.post("/", response_model=ObjectTypeResponse, status_code=status.HTTP_201_CREATED)
async def create_object_type_route(
    object_type: ObjectTypeCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("object-types", "create"))
):
    # AUTHZ-07 (D-01/D-03): the schema is the container of a new object type.
    # When the payload names a parent object type, that parent is a second
    # container — an object-type-level DENY on it is not caught by the schema
    # anchor (the cascade walks upward from the anchor, never sideways), and a
    # child with `inherits_attributes` would otherwise expose the denied
    # parent's attributes. Readability first (404, the route's existing
    # missing-container answer, so invisible and nonexistent look alike), then
    # create (403). Both checks precede the service call, so no ObjectType row
    # can survive a refusal.
    if not current_user.is_superuser:
        for entity_type, container_id in (
            ("schema", object_type.schema_id),
            ("object_type", object_type.parent_id),
        ):
            if container_id is None:
                continue
            await assert_container_access(
                str(current_user.id),
                current_user.is_superuser,
                entity_type=entity_type,
                container_id=container_id,
                action="create",
                not_found_detail="Schema or parent object type not found",
            )
    try:
        db_object_type = await create_object_type(db, object_type, current_user.id)
    except ObjectTypeNameConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except SchemaNotMultilingual as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not db_object_type:
        raise HTTPException(status_code=404, detail="Schema or parent object type not found")
    return db_object_type


@router.get("/", response_model=List[ObjectTypeResponse])
async def list_object_types_route(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("object-types", "read")),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(REFERENCE_DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Maximum records to return"),
    schema_id: uuid.UUID | None = Query(None, description="Filter by schema ID"),
    name: str | None = Query(None, description="Filter by name (case-insensitive substring)"),
    lang: str | None = Query(None, description="Resolve name/description in the given language (falls back to schema default language)"),
    response: Response = None,
):
    items, total = await list_object_types(
        db, skip=skip, limit=limit, schema_id=schema_id,
        user_id=current_user.id, is_superuser=current_user.is_superuser,
        name=name, lang=lang,
    )
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get("/{object_type_id}", response_model=ObjectTypeResponse)
async def get_object_type_route(
    object_type_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("object-types", "read", "object_type", "object_type_id")),
    lang: str | None = Query(None, description="Resolve name/description in the given language (falls back to schema default language)"),
):
    object_type = await get_object_type(db, object_type_id, lang)
    if not object_type:
        raise HTTPException(status_code=404, detail="Object type not found")
    return object_type


@router.get("/{object_type_id}/graph", response_model=GraphResponse)
async def get_object_type_graph_route(
    object_type_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("object-types", "read", "object_type", "object_type_id"))
):
    graph = await get_object_type_graph(
        db, object_type_id, str(current_user.id), current_user.is_superuser
    )
    if graph is None:
        raise HTTPException(status_code=404, detail="Object type not found")
    return graph


@router.patch("/{object_type_id}", response_model=ObjectTypeResponse)
async def update_object_type_route(
    object_type_id: uuid.UUID,
    object_type_update: ObjectTypeUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("object-types", "update", "object_type", "object_type_id"))
):
    # IN-01 / D-17 (319 D-03): a move into another container gates the TARGET
    # container, not only the subject type the route dependency checked.
    # Readability first — an invisible target answers this route's existing
    # missing-container 404, so it is indistinguishable from one that does not
    # exist — then the update action (403). Both checks precede
    # `update_object_type(` because the service commits its own transaction, so
    # a later gate would refuse after the row was re-parented. `parent_id` is
    # gated as well: it is the update-side sibling of the create route's parent
    # gate above (an object-type-level DENY on the parent is not covered by the
    # schema anchor, and a child with `inherits_attributes` reads the parent's
    # attributes).
    if not current_user.is_superuser:
        for entity_type, container_id in (
            ("schema", object_type_update.schema_id),
            ("object_type", object_type_update.parent_id),
        ):
            if container_id is None:
                continue
            await assert_container_access(
                str(current_user.id),
                current_user.is_superuser,
                entity_type=entity_type,
                container_id=container_id,
                action="update",
                not_found_detail="Object type not found",
            )
    try:
        object_type = await update_object_type(db, object_type_id, object_type_update, current_user.id)
    except ObjectTypeNameConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not object_type:
        raise HTTPException(status_code=404, detail="Object type not found")
    return object_type


@router.delete(
    "/{object_type_id}",
    response_model=ContainerDeleteResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def delete_object_type_route(
    object_type_id: uuid.UUID,
    response: Response = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("object-types", "delete", "object_type", "object_type_id"))
):
    """Admit the delete as a worker task and answer 202 (331.2-13, PERF-FIX-08).

    The checks the request can answer stay synchronous and keep their codes:
    404 when the type is missing, 403/record DENY through the dependency, 409 on
    a value lock (``assert_types_deletable``), 409 while an ancestor type's
    delete is active, and 409 while this type's schema or source is being
    deleted (331.2-16). The delete itself runs in the worker, so the request no
    longer waits on Postgres' cascade.
    """
    try:
        loaded = await load_deletable_object_type(db, object_type_id)
    except ValueLockConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    if loaded is None:
        raise HTTPException(status_code=404, detail="Object type not found")
    object_type, _descendant_type_ids = loaded

    await assert_no_ancestor_type_delete(db, object_type_id)
    # 331.2-16 (WR-06): a delete of this type's schema or source removes the
    # type with it. The type's own active delete is excluded — a repeated
    # DELETE of this very type stays idempotent (202, same task id).
    await assert_scope_not_under_deletion(
        db,
        object_type_id=object_type_id,
        exclude_target=(TARGET_OBJECT_TYPE, object_type_id),
    )

    task = await admit_container_delete(
        db,
        entity_type=TARGET_OBJECT_TYPE,
        entity_id=object_type_id,
        display_name=object_type.name,
        actor_id=current_user.id,
    )
    response.headers["Location"] = f"/api/v1/tasks/{task.id}"
    return ContainerDeleteResponse(
        task_id=task.id,
        watchable=delete_task_watchable(
            task,
            actor_id=current_user.id,
            is_superuser=current_user.is_superuser,
        ),
    )
