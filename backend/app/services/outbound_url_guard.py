"""The single outbound-URL predicate for connector endpoints (SESS-07, D-06).

One predicate, applied at three moments:

**Save time** (Core: ``source_service`` / ``target_service``)
    :func:`check_resolved_target` runs before the row is written and checks BOTH
    the literal host and the host's **resolved** answer set. DNS resolution is
    part of the save-time decision: the earlier "literal only at save,
    resolution only at connect" split is superseded by D-06. The lookup is
    bounded by :data:`RESOLVE_TIMEOUT_SECONDS` and goes through the module-level
    :func:`resolve_host_addresses` seam, so the whole backend suite can answer
    every lookup offline and no save test reaches a real resolver.

**Connect time** (plugin: every pull/push — 321-05)
    The same function is called again against a FRESH answer, because the
    save-time answer can be stale, and with ``fail_closed=True``.

**Build time** (LLM client — OPS-05, D-21)
    :func:`check_resolved_target_sync` is the sync twin for call sites that
    cannot await (``get_llm_client`` and ``ctx.llm``): the same
    :func:`check_url_literal` and :func:`is_public_address`, resolved through
    :func:`resolve_host_addresses_sync`. ``LLM_ALLOW_INTERNAL`` is a narrower
    waiver than the endpoint flag: the literal check always runs (and still
    refuses link-local/metadata, unspecified and multicast literals), and only
    the resolved step is skipped.

**The pin** (OPS-05, D-19/D-20)
    :func:`resolve_vetted_addresses` is the returning core: it performs the one
    resolution and hands the vetted set to
    ``outbound_transport.pinned_transport_for``, whose transport dials exactly
    that set. The verdict and the dialled address are therefore one answer set;
    :func:`check_resolved_target` stays the verdict-only face for every caller
    that does not pin.

**The per-endpoint flag**
    ``config["allow_internal_target"] is True`` short-circuits both moments: a
    flagged endpoint is that operator's explicit declaration that this URL is
    internal, and it costs no lookup at all. The flag is read from the endpoint
    row's own config and nowhere else; there is deliberately no process-wide
    switch that disables the guard.

Save-time failure mode, deliberately chosen rather than a gap: a resolution
that answers nothing at all (NXDOMAIN, timeout, resolver error) yields **no
save-time verdict**, so the save proceeds and the connect-time check decides.
A host that answers is checked at save; a host that answers nothing cannot
point anywhere yet. ``fail_closed`` is the switch that turns that no-answer
case into a refusal, and the connect-time caller is the one that passes it —
the layer about to dial a socket must never dial a host it could not vet.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import socket
import urllib.request
from urllib.parse import urlsplit

#: The one config key an endpoint row may carry to waive the address predicate
#: for itself. Only the literal boolean ``True`` is accepted.
ALLOW_INTERNAL_TARGET_KEY = "allow_internal_target"

#: The one bound on a save-time lookup. 321-05 re-exports this to plugins as
#: ``OUTBOUND_RESOLVE_TIMEOUT_SECONDS``, so no plugin seam carries a second
#: literal.
RESOLVE_TIMEOUT_SECONDS = 3.0

_ALLOWED_SCHEMES = frozenset({"http", "https"})

_REFUSAL_MESSAGES = {
    "scheme": "outbound URL refused: the URL scheme must be http or https",
    "host": "outbound URL refused: the URL host is not allowed",
    "address": "outbound URL refused: the URL targets a non-public address",
    "metadata": (
        "outbound URL refused: the URL targets a link-local, unspecified or"
        " multicast address"
    ),
}


class OutboundUrlRefused(ValueError):
    """An endpoint URL is not allowed to be dialled by Core or a connector.

    Subclasses ``ValueError`` so the Source/Target routes' existing
    ``ValueError`` -> 422 mapping applies without a second translation path.
    The message names only the reason (``scheme``, ``host`` or ``address``) and
    never echoes the full submitted URL.
    """


class OutboundMetadataAddressRefused(OutboundUrlRefused):
    """A literal class the LLM opt-in never waives (WR-05, 341.2).

    Subclasses :class:`OutboundUrlRefused` so every existing ``ValueError`` ->
    422 mapping still applies. Only the LLM build names it separately, because
    "set LLM_ALLOW_INTERNAL=true" is the wrong remedy for a metadata or
    unspecified address.
    """


class OutboundResolutionUnavailable(RuntimeError):
    """The host answered nothing at all (NXDOMAIN, timeout, resolver error).

    Deliberately not a ``ValueError``: no ``ValueError`` -> 422 mapping can pick
    it up. The caller decides what a no-answer means — the LLM build refuses it
    as a *transient* failure and retries later, instead of caching a facade
    for a DNS outage.
    """


def _refuse(reason: str) -> None:
    raise OutboundUrlRefused(_REFUSAL_MESSAGES[reason])


def read_allow_internal_flag(config: dict | None) -> bool:
    """Whether ``config`` carries ``allow_internal_target`` as the boolean ``True``.

    Identity, never truthiness: the Jira connector persists submitted config
    unnormalized, so ``"true"``, ``1`` and ``"yes"`` are all refused (T-321-15).
    """
    return isinstance(config, dict) and config.get(ALLOW_INTERNAL_TARGET_KEY) is True


def is_public_address(host: str) -> bool:
    """Whether ``host`` is an IP literal that is globally routable.

    ``False`` for every non-global family (loopback, link-local including the
    metadata address, private, CGNAT, ULA, reserved) and for anything that is not
    an IP literal at all.
    """
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return False


async def resolve_host_addresses(host: str) -> list[str]:
    """The default resolver seam: every unique address ``host`` answers with.

    Module-level and looked up at call time, so a test (or the backend suite's
    autouse conftest double) can replace it with a fake that never touches the
    network. Raises ``OSError`` (including ``socket.gaierror``) on failure.
    """
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None)
    addresses: list[str] = []
    seen: set[str] = set()
    for info in infos:
        address = info[4][0]
        if address not in seen:
            seen.add(address)
            addresses.append(address)
    return addresses


def resolve_host_addresses_sync(
    host: str, timeout: float = RESOLVE_TIMEOUT_SECONDS
) -> list[str]:
    """The sync twin of :func:`resolve_host_addresses` — the build-time seam.

    Used by sync call sites (the LLM client build) that cannot await. The
    blocking ``socket.getaddrinfo`` runs in a single worker thread and the
    caller waits at most ``timeout`` seconds. The executor is deliberately
    **not** used as a context manager: that form calls ``shutdown(wait=True)``
    on exit, which would wait for glibc's resolver retries long after the
    timeout fired — the bound would be a fiction. The abandoned lookup thread
    finishes on its own.

    Raises ``OSError`` (including ``socket.gaierror``) on failure and
    ``concurrent.futures.TimeoutError`` when ``timeout`` elapses; the caller
    decides what either means.
    """
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(socket.getaddrinfo, host, None)
        infos = future.result(timeout=timeout)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    addresses: list[str] = []
    seen: set[str] = set()
    for info in infos:
        address = info[4][0]
        if address not in seen:
            seen.add(address)
            addresses.append(address)
    return addresses


def _require_public_answers(answers: list[str]) -> None:
    """Refuse unless every answer is a globally routable address."""
    for address in answers:
        if not is_public_address(address):
            # One bad answer is enough; never "all must be internal".
            _refuse("address")


def _refuse_metadata_literal(host: str) -> None:
    """Refuse link-local/metadata, unspecified and multicast IP literals.

    The classes the LLM opt-in never waives (WR-05, 341.2): ``169.254.169.254``
    is the cloud metadata endpoint, ``0.0.0.0``/``::`` and multicast are never
    an LLM endpoint. ``ipv4_mapped`` unwraps ``::ffff:169.254.169.254`` so the
    mapped form cannot smuggle the metadata address past the check. A name
    (anything that is not an IP literal) is not inspected here — the opt-in
    skips the resolved step by design (D-21).
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    if address.is_link_local or address.is_unspecified or address.is_multicast:
        raise OutboundMetadataAddressRefused(_REFUSAL_MESSAGES["metadata"])


def check_url_literal(url: str | None, *, allow_internal: bool = False) -> None:
    """Refuse an outbound URL by its literal form only — this performs no DNS.

    Refuses a scheme outside ``{"http", "https"}``, a missing hostname, the
    hostname ``localhost`` or any name ending in ``.localhost``, and an IP
    literal that is not globally routable. An absent/blank URL is not a target
    and is a no-op (a Jira Source may legitimately carry no URL; only its Target
    requires one).

    ``allow_internal`` is the operator's explicit opt-in for their own LLM
    endpoint (D-21): it waives only the ``localhost``/``.localhost`` and
    non-global-IP-literal refusals, so ``http://localhost:11434/v1`` and
    ``http://10.0.0.5:11434/v1`` pass. Link-local/metadata (``169.254.0.0/16``,
    ``fe80::/10``, including the IPv4-mapped form), unspecified (``0.0.0.0``,
    ``::``) and multicast literals stay refused under the opt-in (WR-05): a
    cloud metadata endpoint is not the internal LLM endpoint the flag documents.
    The scheme and missing-host refusals stay unconditional in both directions.
    The default ``False`` is every connector caller —
    ``check_resolved_target`` passes no flag, so the connector/plugin path is
    unchanged (D-20/D-22).
    """
    if url is None or not str(url).strip():
        return
    try:
        parts = urlsplit(str(url).strip())
        host = parts.hostname
    except ValueError:
        _refuse("host")
        return
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        _refuse("scheme")
    if not host:
        _refuse("host")
    if allow_internal:
        _refuse_metadata_literal(host)
        return
    host = host.lower()
    if host == "localhost" or host.endswith(".localhost"):
        _refuse("host")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return
    if not address.is_global:
        _refuse("address")


async def resolve_vetted_addresses(
    url: str | None,
    *,
    allow_internal: bool = False,
    fail_closed: bool = False,
    resolver=None,
    timeout: float = RESOLVE_TIMEOUT_SECONDS,
) -> list[str] | None:
    """Vet an outbound URL and return the answer set that was checked.

    The returning core behind :func:`check_resolved_target` and the SSRF pin
    (OPS-05): the callers that only need a verdict discard the list, while
    ``outbound_transport.pinned_transport_for`` dials exactly this set, so the
    vetting resolution is the only resolution between verdict and connect.

    Returns ``None`` when there is no answer set to pin:

    * ``allow_internal`` is true — the endpoint's own waiver, no lookup at all;
    * the host is an IP literal — dialled directly, nothing to resolve;
    * the resolution answered nothing and this is save time
      (``fail_closed=False``) — no verdict yet, the connect-time check decides.

    Every refusal raises :class:`OutboundUrlRefused` from the exact condition
    the predicate always used. ``resolver``/``timeout`` are the same seams:
    production callers pass neither.
    """
    if allow_internal:
        return None
    check_url_literal(url)
    if url is None:
        return None
    try:
        host = urlsplit(str(url).strip()).hostname
    except ValueError:
        _refuse("host")
        return None
    if not host:
        _refuse("host")
    host = host.lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # check_url_literal already refused a non-global literal; nothing to
        # resolve for an address that is dialled directly.
        return None

    try:
        answers = await asyncio.wait_for(
            (resolver or resolve_host_addresses)(host), timeout
        )
    except (OSError, asyncio.TimeoutError):
        if fail_closed:
            _refuse("address")
        return None
    if not answers:
        if fail_closed:
            _refuse("address")
        return None
    _require_public_answers(answers)
    return list(answers)


async def check_resolved_target(
    url: str | None,
    *,
    allow_internal: bool = False,
    fail_closed: bool = False,
    resolver=None,
    timeout: float = RESOLVE_TIMEOUT_SECONDS,
) -> None:
    """Refuse an outbound URL against its literal host AND its resolved answers.

    The single entry point Core and the plugin share. Returns immediately when
    ``allow_internal`` is true, so a flagged endpoint costs no lookup at all.

    ``fail_closed`` selects what a no-answer resolution means: the default
    ``False`` (save time) produces no verdict — the connect-time check decides —
    while ``True`` (connect time, 321-05) raises, because the layer about to
    dial must not dial a host it could not vet.

    This is the verdict-only face of :func:`resolve_vetted_addresses`; the pin
    consumes the same core's answer set directly.
    """
    await resolve_vetted_addresses(
        url,
        allow_internal=allow_internal,
        fail_closed=fail_closed,
        resolver=resolver,
        timeout=timeout,
    )


def env_proxy_applies(url: str) -> bool:
    """Whether an operator-configured egress proxy applies to ``url``'s host.

    Built on the public :mod:`urllib.request` helpers that ``httpx`` itself
    consults, so the answer matches the environment exactly as a default
    ``httpx.AsyncClient`` would read it: a proxy named for the URL's scheme (or
    ``ALL_PROXY``) applies unless ``NO_PROXY`` exempts the host.

    This is the one exception to the pin (review decision 2026-12-12): an
    explicit ``transport=`` makes httpx ignore environment proxies, so pinning
    would silently cut a proxy-only installation off from its target — with a
    proxy configured, the operator's proxy is the egress control point and it
    resolves the target.
    """
    try:
        parts = urlsplit(str(url).strip())
    except ValueError:
        return False
    host = parts.hostname
    if not host:
        return False
    proxies = urllib.request.getproxies_environment()
    selected = proxies.get(parts.scheme.lower()) or proxies.get("all")
    if not selected:
        return False
    return not urllib.request.proxy_bypass_environment(host, proxies)


def check_resolved_target_sync(
    url: str | None,
    *,
    allow_internal: bool = False,
    resolver=None,
    timeout: float = RESOLVE_TIMEOUT_SECONDS,
) -> None:
    """The sync build-time verdict: literal host plus the resolved answers.

    The twin of :func:`check_resolved_target` for sync call sites (the LLM
    client build): both use :func:`check_url_literal` and
    :func:`is_public_address`; this one resolves through
    :func:`resolve_host_addresses_sync`.

    Ordering differs from the async path on purpose: ``check_resolved_target``
    returns on ``allow_internal`` *before* the literal check (a connector
    endpoint flagged ``allow_internal_target`` is trusted by design, D-20),
    while here the literal check always runs — with the opt-in passed in — so a
    non-http(s) scheme and a missing host stay refused even under the LLM
    opt-in, and only then does the opt-in return before any lookup (D-21).

    An applicable environment proxy also skips only the resolved step: the
    proxy resolves the target, so a proxy-only installation whose local DNS
    cannot resolve the LLM host keeps its client. The literal refusals still
    hold.

    Raises :class:`OutboundUrlRefused` for a non-public answer and
    :class:`OutboundResolutionUnavailable` when the host answered nothing, so
    the caller can tell a cacheable refusal from a transient lookup failure.
    """
    if url is None or not str(url).strip():
        return
    check_url_literal(url, allow_internal=allow_internal)
    if allow_internal:
        return
    try:
        host = urlsplit(str(url).strip()).hostname
    except ValueError:
        _refuse("host")
        return
    if not host:
        _refuse("host")
    host = host.lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # check_url_literal already refused a non-global literal; an address
        # that passed is dialled directly, nothing to resolve.
        return
    if env_proxy_applies(url):
        return
    try:
        answers = (resolver or resolve_host_addresses_sync)(host)
    except (OSError, concurrent.futures.TimeoutError):
        raise OutboundResolutionUnavailable(
            "outbound URL resolution failed"
        ) from None
    if not answers:
        raise OutboundResolutionUnavailable("outbound URL resolution failed")
    _require_public_answers(answers)
