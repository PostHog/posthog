"""Keep egress-proxy failures recognizable as proxy failures under urllib3 2.

urllib3 wraps a connect failure as `ProxyError('Unable to connect to proxy', ...)` only while
`has_connected_to_proxy` is false. urllib3 2 sets that flag once the TCP connection to the proxy
opens, before it sends `CONNECT`. A proxy that then hangs up or never answers the `CONNECT` raises
the same `Connection aborted.` or `Read timed out.` that a failing source host raises, and the
transient egress classification in `sources/common/errors.py` cannot tell the two apart.

Setting the flag only after the tunnel opens restores the urllib3 1.x behavior, where every failure
before the tunnel was up surfaced as a proxy error.
"""

from typing import Any

from urllib3.connection import HTTPConnection

_PATCHED_MARKER = "_posthog_flags_proxy_after_tunnel"


def install() -> None:
    if getattr(HTTPConnection, _PATCHED_MARKER, False):
        return
    original_tunnel = HTTPConnection._tunnel

    def _tunnel(self: HTTPConnection, *args: Any, **kwargs: Any) -> None:
        self._has_connected_to_proxy = False
        original_tunnel(self, *args, **kwargs)
        self._has_connected_to_proxy = True

    HTTPConnection._tunnel = _tunnel  # type: ignore[method-assign]
    setattr(HTTPConnection, _PATCHED_MARKER, True)
