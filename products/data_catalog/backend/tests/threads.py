from collections.abc import Callable
from typing import Any

from asgiref.sync import sync_to_async


def on_test_thread(function: Callable[..., Any], thread_sensitive: bool = False) -> Callable[..., Any]:
    """Stand in for database_sync_to_async. The test's transaction is visible only on the test thread's connection."""
    return sync_to_async(function, thread_sensitive=True)
