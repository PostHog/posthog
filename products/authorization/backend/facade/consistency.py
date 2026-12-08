from collections.abc import Iterator
from contextlib import contextmanager

from ..logic.session import scope


@contextmanager
def fresh_authorization() -> Iterator[None]:
    """Read current grants when a decision must be checked again after a lock or other wait."""
    with scope(fresh=True):
        yield
