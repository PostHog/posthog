"""Keep egress-proxy failures recognizable as proxy failures under urllib3 2.

urllib3 wraps a connect failure as `ProxyError('Unable to connect to proxy', ...)` only while
`has_connected_to_proxy` is false. urllib3 2 sets that flag once the TCP connection to the proxy
opens, before it sends `CONNECT`. A proxy that then hangs up or never answers the `CONNECT` raises
the same `Connection aborted.` or `Read timed out.` that a failing destination raises.

The patch keeps the flag false until the tunnel is up, so every failure before then surfaces as a
proxy error, as it did in urllib3 1.x. A failure that is not a status reply is re-raised as
`EgressProxyTunnelDropped`, so classifiers can tell a proxy that dropped the `CONNECT` from a
destination that dropped the connection later. Code that classifies egress-proxy failures by message
relies on this: the warehouse sources egress classifiers, the data modeling Trino connect-failure
check and the Modal sandbox proxy check.

`PostHogConfig.ready()` patches urllib3 for every process.
"""

import http.client

from urllib3.connection import HTTPConnection

_PATCHED_MARKER = "_posthog_flags_proxy_after_tunnel"

# `http.client` raises this prefix for a non-200 reply to `CONNECT`. Callers match the status in it.
_TUNNEL_STATUS_PREFIX = "Tunnel connection failed:"


class EgressProxyTunnelDropped(OSError):
    """The proxy accepted the TCP connection, then dropped or timed out the `CONNECT` without a status."""


def install() -> None:
    if getattr(HTTPConnection, _PATCHED_MARKER, False):
        return
    original_tunnel = HTTPConnection._tunnel

    def _tunnel(self: HTTPConnection, *args: object, **kwargs: object) -> None:
        self._has_connected_to_proxy = False
        try:
            original_tunnel(self, *args, **kwargs)
        except (OSError, http.client.HTTPException) as e:
            if str(e).startswith(_TUNNEL_STATUS_PREFIX):
                raise
            raise EgressProxyTunnelDropped(f"Proxy dropped the CONNECT: {e!r}") from e
        self._has_connected_to_proxy = True

    HTTPConnection._tunnel = _tunnel  # type: ignore[method-assign]
    setattr(HTTPConnection, _PATCHED_MARKER, True)
