from collections.abc import Callable

from django.dispatch import Signal

step_succeeded = Signal()


def on_step_succeeded(handler: Callable[..., None], *, dispatch_uid: str) -> None:
    step_succeeded.connect(handler, dispatch_uid=dispatch_uid)
