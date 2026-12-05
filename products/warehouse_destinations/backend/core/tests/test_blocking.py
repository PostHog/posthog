import asyncio
from threading import Event

import pytest

from products.warehouse_destinations.backend.core.blocking import run_blocking


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancellations", [("shutdown",), ("shutdown", "timeout")], ids=["worker-error", "cancelled-again"]
)
async def test_run_blocking_waits_for_the_worker_and_preserves_cancellation(cancellations: tuple[str, ...]) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()

    def upload() -> None:
        loop.call_soon_threadsafe(started.set)
        release.wait()
        raise ConnectionError("upload interrupted")

    caller = asyncio.create_task(run_blocking(upload))
    try:
        await started.wait()
        for reason in cancellations:
            caller.cancel(reason)
            done, _ = await asyncio.wait({caller}, timeout=0)
            assert not done
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError, match="^shutdown$"):
        await caller
