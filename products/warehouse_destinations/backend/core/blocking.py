import asyncio
from collections.abc import Callable
from contextlib import suppress


async def run_blocking[**P, T](func: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        await asyncio.wait((task,))
    except asyncio.CancelledError:
        # Cancelling wait() leaves the worker running. Keep the caller's resources open until it finishes.
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait((task,))
        if not task.cancelled():
            task.exception()
        raise
    return task.result()
