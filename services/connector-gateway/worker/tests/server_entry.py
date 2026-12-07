"""Runs the worker with forkservers that serve the test handlers: `python -m worker.tests.server_entry`."""

from ..server import main

if __name__ == "__main__":
    main(forkserver_module="worker.tests.forkserver_entry")
