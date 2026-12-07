"""A forkserver entry module whose registry module starts a thread when it is imported, as some libraries do."""

import sys
import threading

from ..actions import ActionRegistry
from ..isolation import main

_stop = threading.Event()
threading.Thread(target=_stop.wait, name="import-time", daemon=True).start()

REGISTRY = ActionRegistry()


if __name__ == "__main__":
    sys.exit(main(sys.argv, load_registry=lambda: REGISTRY))
