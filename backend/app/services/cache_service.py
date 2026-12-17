from hashlib import md5
import json
import logging
import random

from app.db.redis import get_redis

logger = logging.getLogger(__name__)

CACHE_TTL_LIST = 60
CACHE_TTL_ENTITY = 300

# Per-entity TTL tiers:
#   Static       – 900s entity, 300s list
#   Semi-static  – 300s entity, 120s list
#   Volatile     –  60s entity,  30s list
ENTITY_TTLS: dict[str, dict[str, int]] = {
    # Static
    "source":          {"entity": 900, "list": 300},
    "icon":            {"entity": 900, "list": 300},
    "attribute_type":  {"entity": 900, "list": 300},
    "reference_type":  {"entity": 900, "list": 300},
    # Semi-static
    "schema":          {"entity": 300, "list": 120},
    "object_type":     {"entity": 300, "list": 120},
    "status":          {"entity": 300, "list": 120},
    "target":          {"entity": 300, "list": 120},
    # Volatile
    "object":          {"entity": 60,  "list": 30},
    "object_value":    {"entity": 60,  "list": 30},
    "object_ref":      {"entity": 60,  "list": 30},
    "task":            {"entity": 60,  "list": 30},
    "import":          {"entity": 60,  "list": 30},
    "export":          {"entity": 60,  "list": 30},
    "schedule":        {"entity": 60,  "list": 30},
    "service_account": {"entity": 60,  "list": 30},
    "user_permissions": {"entity": 60, "list": 60},
}


def _resolve_ttl(entity_type: str | None, ttl: int | None, is_list: bool = False) -> int:
    """Resolve effective TTL from optional entity_type + optional explicit ttl.

    Explicit ttl always wins. Falls back to per-entity TTL if entity_type is
    known, otherwise returns the module-level default constants.
    """
    if ttl is not None:
        return ttl
    if entity_type and entity_type in ENTITY_TTLS:
        return ENTITY_TTLS[entity_type]["list" if is_list else "entity"]
    return CACHE_TTL_LIST if is_list else CACHE_TTL_ENTITY


def build_cache_key(entity_type: str, entity_id: str) -> str:
    return f"cache:{entity_type}:{entity_id}"


def build_list_cache_key(entity_type: str, **params) -> str:
    params_hash = md5(
        str(sorted(params.items())).encode()
    ).hexdigest()[:8]
    return f"cache:{entity_type}:list:{params_hash}"


def build_tag_key(entity_type: str) -> str:
    return f"tag:{entity_type}"


async def get_cached(key: str) -> dict | list | None:
    try:
        redis = await get_redis()
        value = await redis.get(key)
        if value is not None:
            result = json.loads(value)
            # ~1% sampled logging for observability
            if random.random() < 0.01:
                logger.info("cache:%s:hit", key)
            return result
        # ~1% sampled logging for observability
        if random.random() < 0.01:
            logger.info("cache:%s:miss", key)
        return None
    except Exception as e:
        logger.exception("Cache get error for key %s", key)
        return None


async def set_cached(key: str, value: dict | list, ttl: int | None = None, entity_type: str | None = None):
    try:
        redis = await get_redis()
        resolved_ttl = _resolve_ttl(entity_type, ttl, is_list=False)
        await redis.setex(key, resolved_ttl, json.dumps(value, default=str))
    except Exception as e:
        logger.exception("Cache set error for key %s", key)


async def set_cached_with_tags(
    key: str, value: dict | list, tags: list[str],
    ttl: int | None = None, entity_type: str | None = None,
    is_list: bool = True,
):
    """Cache a value and register it in its tags, never shortening a tag's life.

    A tag must outlive every member it lists (M3): a 30 s member written after a
    300 s one used to reset the tag to 30 s and leave the live 300 s member
    unreachable-but-uninvalidatable. The extension is two atomic commands —
    ``EXPIRE NX`` gives a tag that has no expiry yet the member's TTL, then
    ``EXPIRE GT`` raises an existing expiry only when the member's TTL is longer.
    Each command is atomic and monotone on its own, so two writers racing on the
    same tag cannot shorten it either; there is no read-then-write pair to
    interleave. After the ``sadd`` the tag always exists, so the "no such key"
    answer (-2) cannot occur.
    """
    try:
        resolved_ttl = _resolve_ttl(entity_type, ttl, is_list=is_list)
        await set_cached(key, value, resolved_ttl, entity_type)
        redis = await get_redis()
        for tag in tags:
            await redis.sadd(tag, key)
            await redis.expire(tag, resolved_ttl, nx=True)
            await redis.expire(tag, resolved_ttl, gt=True)
    except Exception as e:
        logger.exception("Cache set with tags error for key %s", key)


async def set_cached_many_with_tags(
    entries: list[tuple[str, dict | list, list[str]]],
    ttl: int | None = None,
    entity_type: str | None = None,
    is_list: bool = False,
) -> None:
    """Write several tagged entries in one pipeline with the single-write rules.

    Every entry issues exactly the commands :func:`set_cached_with_tags` issues
    — ``SETEX``, then per tag ``SADD``/``EXPIRE NX``/``EXPIRE GT`` — so a batch
    write can neither shorten a tag's life nor leave a live member unreachable
    (M3). One pipeline instead of four round trips per id; used by the batched
    record-permission resolver, where all entries share one TTL.
    """
    if not entries:
        return
    try:
        resolved_ttl = _resolve_ttl(entity_type, ttl, is_list=is_list)
        redis = await get_redis()
        pipe = redis.pipeline()
        for key, value, tags in entries:
            pipe.setex(key, resolved_ttl, json.dumps(value, default=str))
            for tag in tags:
                pipe.sadd(tag, key)
                pipe.expire(tag, resolved_ttl, nx=True)
                pipe.expire(tag, resolved_ttl, gt=True)
        await pipe.execute()
    except Exception:
        logger.exception("Cache set-many with tags error")


async def invalidate_by_tags(tags: list[str]):
    try:
        redis = await get_redis()
        for tag in tags:
            keys = await redis.smembers(tag)
            if keys:
                await redis.delete(*keys, tag)
            else:
                await redis.delete(tag)
    except Exception as e:
        logger.exception("Cache invalidate error for tags %s", tags)


async def invalidate_entity_cache(entity_type: str):
    await invalidate_by_tags([build_tag_key(entity_type)])


# The four list namespaces one Object write can change (H2): the value itself,
# the Object row (a `Name` write moves `Object.name`), the reference lists and
# the searchable projection. One write must purge all four through ONE call, so
# a producer cannot forget a namespace while the others purge theirs.
OBJECT_WRITE_CACHE_NAMESPACES = ("object", "object_value", "object_ref", "search")


async def invalidate_object_write_caches() -> None:
    """Drop every cache namespace one Object/value write can change, in one call.

    The single entry point for a composite write's post-commit purge (the REST
    value routes and the object routes' value branch). Implemented as ONE
    ``invalidate_by_tags`` call over the four tag keys — the per-tag member walk
    is the same work, but the write has exactly one purge call to make and the
    "which half of the write changed" question is gone. Fail-open like every
    other tag invalidation: a Redis outage never turns a committed write into an
    error.
    """
    await invalidate_by_tags(
        [build_tag_key(entity_type) for entity_type in OBJECT_WRITE_CACHE_NAMESPACES]
    )


async def invalidate_user_permissions_cache(user_ids: list) -> None:
    try:
        redis = await get_redis()
        keys = [build_cache_key("user_permissions", str(uid)) for uid in user_ids]
        if keys:
            await redis.delete(*keys)
    except Exception:
        logger.exception("Failed to invalidate user_permissions cache")
