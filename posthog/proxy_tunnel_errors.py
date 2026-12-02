"""Keep egress-proxy failures recognizable as proxy failures under urllib3 2.

urllib3 wraps a connect failure as `ProxyError('Unable to connect to proxy', ...)` only while
`has_connected_to_proxy` is false. urllib3 2 sets that flag once the TCP connection to the proxy
opens, before it sends `CONNECT`. A proxy that then hangs up or never answers the `CONNECT` raises
the same `Connection aborted.` or `Read timed out.` that a failing destination raises.

Setting the flag only after the tunnel opens restores the urllib3 1.x behavior, where every failure
before the tunnel was up surfaced as a proxy error. Code that classifies egress-proxy failures by
message relies on this: the warehouse sources egress classifiers, the data modeling Trino
connect-failure check and the Modal sandbox proxy check.

`PostHogConfig.ready()` patches urllib3 for every process. The Snowflake connector bundles its own
urllib3, so the modules that use it call `install_for_vendored_snowflake` where they import it. Doing
that here would put the heavy connector import on the startup path of every process.
"""

from typing import cast

from urllib3.connection import HTTPConnection

_PATCHED_MARKER = "_posthog_flags_proxy_after_tunnel"


def install(connection_class: type[HTTPConnection] = HTTPConnection) -> None:
    if connection_class.__dict__.get(_PATCHED_MARKER, False):
        return
    original_tunnel = connection_class._tunnel

    def _tunnel(self: HTTPConnection, *args: object, **kwargs: object) -> None:
        self._has_connected_to_proxy = False
        original_tunnel(self, *args, **kwargs)
        self._has_connected_to_proxy = True

    connection_class._tunnel = _tunnel  # type: ignore[method-assign]
    setattr(connection_class, _PATCHED_MARKER, True)


def install_for_vendored_snowflake() -> None:
    try:
        from snowflake.connector.vendored.urllib3.connection import (  # noqa: PLC0415
            HTTPConnection as SnowflakeHTTPConnection,
        )
    except ImportError:
        return
    install(cast(type[HTTPConnection], SnowflakeHTTPConnection))
