"""A pinned outbound transport: dial exactly the address the guard vetted.

OPS-05 / D-19/D-20 close the DNS-rebinding window between the SSRF guard's
resolution and the socket. Today :func:`check_resolved_target` resolves the host
and refuses non-public answers, but ``httpx`` then resolves the host **again**
and may dial a different answer. This module consumes the guard's own answer set
as the only input:

* :class:`PinnedAsyncHTTPTransport` rewrites the request's URL host to a vetted
  address before handing it to ``httpcore``, while the original hostname stays
  the ``Host`` header (set at request build) and the TLS SNI name
  (``extensions["sni_hostname"]``). A request for any other host is refused, so
  a redirect or a reused transport can never carry the PAT to a host it was not
  vetted for.
* :func:`pinned_transport_for` performs the one verdict
  (:func:`resolve_vetted_addresses`, ``fail_closed=True``) and builds the pin
  from that same answer set — no second resolution exists to rebind.

The pin is skipped — ``None`` — for an endpoint that waived the guard
(``allow_internal_target: true``: the caller uses the normal transport), for an
IP-literal URL (dialled directly), and when an operator-configured egress proxy
applies to the URL (:func:`env_proxy_applies`). With a proxy, the proxy is the
egress control point and it resolves the target; an explicit ``transport=``
would otherwise silently bypass an installation's only route to Jira. The
connect-time verdict still runs in that case — the proxy never waives it.

No package is added: ``httpx`` 0.28.1 and ``httpcore`` 1.0.9 provide the hook
(``AsyncHTTPTransport.handle_async_request`` builds a ``httpcore.Request`` from
``request.url.raw_host``; httpcore dials it and uses ``sni_hostname`` for TLS).
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from app.services.outbound_url_guard import (
    RESOLVE_TIMEOUT_SECONDS,
    env_proxy_applies,
    resolve_vetted_addresses,
)


class PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """An ``httpx`` transport that dials one vetted address set for one host.

    ``hostname`` is the host the guard vetted; ``addresses`` is the set it
    resolved, tried in order. On a connect failure (``ConnectError`` or
    ``ConnectTimeout`` — the latter is not a subclass of the former in httpx
    0.28.1, and a blackholed first answer must not consume the whole attempt)
    the next address is tried; ``ReadTimeout``/``WriteTimeout`` are never
    replayed, because the request already reached the far end.

    The request handed to ``httpcore`` carries the vetted address in its URL, the
    original hostname in the ``Host`` header (httpx set it at request build and
    this class never rewrites it), and the original hostname as
    ``extensions["sni_hostname"]`` so the certificate is still validated for the
    name the operator configured.
    """

    def __init__(self, hostname: str, addresses: list[str], **kwargs) -> None:
        # The parent builds ``self._pool``; without it the first request raises
        # ``AttributeError: '_pool'`` instead of connecting.
        super().__init__(**kwargs)
        if not addresses:
            raise ValueError("pinned transport requires at least one vetted address")
        self._hostname = hostname.lower()
        self._addresses = list(addresses)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != self._hostname:
            raise httpx.ConnectError(
                "pinned transport refused a host it was not vetted for",
                request=request,
            )
        last_error: Exception | None = None
        for address in self._addresses:
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=request.headers,
                stream=request.stream,
                extensions={
                    **request.extensions,
                    "sni_hostname": self._hostname.encode(),
                },
            )
            try:
                return await super().handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = exc
        assert last_error is not None
        raise last_error


async def pinned_transport_for(
    url: str,
    *,
    allow_internal: bool = False,
    resolver=None,
    timeout: float = RESOLVE_TIMEOUT_SECONDS,
) -> PinnedAsyncHTTPTransport | None:
    """Vet ``url`` once and return the transport that dials that answer set.

    ``None`` means "no pin, use the normal transport":

    * ``allow_internal`` — the endpoint waived the guard (D-19);
    * the host is an IP literal — dialled directly, nothing to resolve;
    * an environment proxy applies (:func:`env_proxy_applies`) — the proxy
      resolves the target and the pin would silently bypass it. The full
      fail-closed verdict still ran before this branch, so the proxy never
      waives a refusal.

    A refused URL raises :class:`OutboundUrlRefused`; the SDK facade translates
    it to the plugin's bounded ``PluginTaskError``.
    """
    addresses = await resolve_vetted_addresses(
        url,
        allow_internal=allow_internal,
        fail_closed=True,
        resolver=resolver,
        timeout=timeout,
    )
    if addresses is None:
        return None
    if env_proxy_applies(url):
        return None
    hostname = urlsplit(str(url).strip()).hostname
    if not hostname:
        # Unreachable: resolve_vetted_addresses refuses a blank host first.
        return None
    return PinnedAsyncHTTPTransport(hostname=hostname, addresses=addresses)
