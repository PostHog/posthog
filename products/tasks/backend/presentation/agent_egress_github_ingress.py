import re
import asyncio
from collections.abc import Awaitable, Callable

from asgiref.typing import ASGIReceiveCallable, ASGIReceiveEvent, ASGISendCallable, Scope

from products.tasks.backend.presentation.views.agent_egress_github import MAX_REQUEST_BYTES

UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
READ_PATH = (
    rf"api/projects/(?P<parent_lookup_team_id>[1-9][0-9]*)/internal/agent_egress/runs/(?P<run_id>{UUID_PATTERN})"
    rf"/executions/(?P<execution_id>{UUID_PATTERN})/github_read/"
)


class GitHubReadASGI:
    def __init__(self, handler: Callable[..., Awaitable[None]]) -> None:
        self.handler = handler
        self.slots = asyncio.Semaphore(4)

    async def __call__(self, scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if scope["type"] != "http":
            raise ValueError("Only HTTP is supported")
        if (scope.get("client") or ("", 0))[0] not in {"127.0.0.1", "::1"}:
            await self._reject(send, 403)
            return
        if scope["method"] != "POST" or re.fullmatch(rf"/{READ_PATH}", scope["path"]) is None:
            await self._reject(send, 404)
            return
        if self.slots.locked():
            await self._reject(send, 503)
            return
        async with self.slots:
            body = bytearray()
            try:
                async with asyncio.timeout(3):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        if message["type"] != "http.request":
                            await self._reject(send, 400)
                            return
                        chunk = message.get("body", b"")
                        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                            await self._reject(send, 413)
                            return
                        body.extend(chunk)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                await self._reject(send, 408)
                return
            delivered = False

            async def buffered_receive() -> ASGIReceiveEvent:
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

            await self.handler(scope, buffered_receive, send)

    @staticmethod
    async def _reject(send: ASGISendCallable, status: int) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"cache-control", b"no-store")],
                "trailers": False,
            }
        )
        await send({"type": "http.response.body", "body": b"", "more_body": False})
