from urllib.parse import urlsplit, urlunsplit


def _canonical(url: str | None) -> str | None:
    if url is None:
        return None
    stripped = url.strip()
    if not stripped:
        return None
    try:
        parts = urlsplit(stripped)
    except ValueError:
        return stripped
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, "")
    )


def endpoint_url_changed(submitted: str | None, persisted: str | None) -> bool:
    """Whether a submitted Source/Target URL names a different endpoint.

    A cosmetic edit (trailing slash, host or scheme case, surrounding blanks,
    fragment) is no change: it keeps the stored text, so the connector binding,
    the URL revision and the endpoint's service-account tokens stay intact.
    Mirrors the Jira connector's ``normalize_url`` comparison.
    """
    if submitted is None:
        return False
    return _canonical(submitted) != _canonical(persisted)
