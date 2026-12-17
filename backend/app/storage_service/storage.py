import asyncio
import os
import tempfile
import uuid

BLOB_LIST_DEFAULT_LIMIT = 1000
"""Keys per page of the read-only bucket listing."""

BLOB_LIST_MAX_LIMIT = 5000
"""Upper bound for a requested page size; a larger value is clamped down."""


def _is_canonical_uuid_name(name: str) -> bool:
    """True only for the exact lower-case hyphenated form ``str(uuid.uuid4())``.

    ``uuid.UUID()`` alone also accepts upper case, braces, a ``urn:uuid:`` prefix
    and dash-less hex. None of those can ever equal a ``storage_key`` written as
    ``str(uuid.uuid4())`` (``app/services/object_file_service.py``), so listing
    one would report a key the DELETE route resolves elsewhere and answers 404
    for — the phantom deletion would then be counted on every sweep.
    """
    try:
        return str(uuid.UUID(name)) == name
    except (AttributeError, TypeError, ValueError):
        return False


def list_blob_page(
    bucket_root: str,
    *,
    after: str | None = None,
    limit: int = BLOB_LIST_DEFAULT_LIMIT,
) -> dict:
    """Enumerate one page of a bucket read-only, in global key order.

    The layout is ``resolve_shard_path()``'s invariant: every blob lives at
    ``{bucket_root}/{key[:2]}/{key}``. Shard directories and blob entries are
    therefore walked in sorted order, which is the global key order, and the walk
    stops after the shard that fills the page — one page costs one page of
    ``stat`` calls instead of a rescan of the remaining bucket.

    Excluded deliberately, so an unreachable or transient file can never become
    a sweep candidate:

    * a ``.upload-*`` name — the temp file of a crashed atomic write, never a blob;
    * a symlink (``is_dir``/``is_file`` are both checked with
      ``follow_symlinks=False``) — the listing does not report content that does
      not live in the shard layout it claims to walk;
    * a name that is not the canonical lower-case UUID form, or that does not
      sit in its own shard (``name[:2] == shard name``) — nothing could reference
      or delete it through the routes.

    An absent ``bucket_root`` answers ``bucket_exists: False`` instead of an empty
    key list: an unmounted volume must never look like an empty, consistent
    bucket.
    """
    limit = max(1, min(int(limit), BLOB_LIST_MAX_LIMIT))
    if not os.path.isdir(bucket_root):
        return {"bucket_exists": False, "keys": [], "truncated": False}

    shard_names = sorted(
        entry.name
        for entry in os.scandir(bucket_root)
        if len(entry.name) == 2 and entry.is_dir(follow_symlinks=False)
    )
    if after is not None:
        # Every key of an earlier shard sorts before `after` by construction,
        # so paging must not rescan those shards.
        shard_names = [name for name in shard_names if name >= after[:2]]

    keys: list[dict] = []
    for shard_name in shard_names:
        shard_path = os.path.join(bucket_root, shard_name)
        for entry in sorted(os.scandir(shard_path), key=lambda item: item.name):
            name = entry.name
            if name.startswith(".upload-"):
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            if name[:2] != shard_name:
                continue
            if not _is_canonical_uuid_name(name):
                continue
            if after is not None and name <= after:
                continue
            stat_result = entry.stat(follow_symlinks=False)
            keys.append(
                {
                    "key": name,
                    "mtime": stat_result.st_mtime,
                    "size": stat_result.st_size,
                }
            )
        if len(keys) > limit:
            # One entry beyond the page is enough to answer `truncated`; the rest
            # of the bucket is never scanned.
            break
    return {
        "bucket_exists": True,
        "keys": keys[:limit],
        "truncated": len(keys) > limit,
    }


def _remove_if_present(path: str) -> None:
    """Remove a temp blob file when the failed write left one behind."""
    if os.path.exists(path):
        os.remove(path)


async def write_blob_atomic(final_path: str, chunks) -> int:
    """Stream chunks into a temp file in the same shard dir, fsync, atomic rename.

    The temp file MUST live in the same directory as final_path (same
    filesystem) — os.replace() across mounts raises EXDEV. On any exception the
    temp file is removed and the exception re-raised. Returns total bytes.

    chmod 0o660 before the rename keeps blobs group-readable/writable,
    consistent with the K8s group-0 ownership model (fsGroup: 0, no fixed
    runAsUser) — mkstemp's default 0600 would strand blobs unreadable by any
    UID other than the one that wrote them.
    """
    shard_dir = os.path.dirname(final_path)
    os.makedirs(shard_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=shard_dir, prefix=".upload-")
    total = 0
    try:
        with os.fdopen(fd, "wb") as f:
            async for chunk in chunks:
                f.write(chunk)
                total += len(chunk)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o660)
        os.replace(tmp_path, final_path)
    except Exception:
        await asyncio.to_thread(_remove_if_present, tmp_path)
        raise
    return total


def iterfile_from_open_file(f, chunk_size: int = 65536):
    """Sync generator over an already-open file handle, closed in a finally.

    Used by fetch_blob to eliminate the TOCTOU window between an isfile()
    check and the first read — the caller opens the file itself so a missing
    blob raises FileNotFoundError before any response headers are sent.
    """
    try:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        f.close()


def delete_blob(path: str) -> bool:
    """Immediately unlink the blob (no soft-delete); return whether it existed."""
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False