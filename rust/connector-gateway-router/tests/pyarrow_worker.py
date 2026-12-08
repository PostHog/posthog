"""A pyarrow Flight server that stands in for a connector-gateway worker in `tests/pyarrow.rs`.

Actions:
- `echo`: one result, the JSON of the headers the server received.
- `raise:<name>`: raise the named `pyarrow.flight` or builtin exception.
- `refuse:<reason>`: refuse the call before starting it, with the router's refusal marker.
- `slow`: wait until the call is cancelled, at most 10 seconds.
"""

import sys
import json
import time
import builtins

import pyarrow
import pyarrow.flight as flight


class HeadersMiddleware(flight.ServerMiddleware):
    def __init__(self, headers):
        self.headers = headers


class HeadersFactory(flight.ServerMiddlewareFactory):
    def start_call(self, info, headers):
        return HeadersMiddleware(headers)


class Worker(flight.FlightServerBase):
    def do_action(self, context, action):
        # The router only forwards contract actions, so the test puts the behavior in the body.
        kind = json.loads(action.body.to_pybytes())["test_behavior"]
        if kind == "echo":
            headers = context.get_middleware("headers").headers
            yield flight.Result(pyarrow.py_buffer(json.dumps(headers).encode()))
        elif kind.startswith("raise:"):
            name = kind.split(":", 1)[1]
            error = getattr(flight, name, None) or getattr(pyarrow, name, None) or getattr(builtins, name)
            raise error(f"raised {name}")
        elif kind.startswith("refuse:"):
            reason = kind.split(":", 1)[1]
            raise flight.FlightUnavailableError(f"worker is {reason}", f"connector-gateway-refused:{reason}".encode())
        elif kind == "slow":
            deadline = time.monotonic() + 10
            while not context.is_cancelled() and time.monotonic() < deadline:
                # pyarrow only offers a cancellation flag to poll, not one to wait on.
                time.sleep(0.01)  # nosemgrep: no-fixed-sleeps-in-tests
            yield flight.Result(pyarrow.py_buffer(b"late"))
        else:
            raise flight.FlightServerError(f"unknown action {kind}")


def main() -> None:
    port = int(sys.argv[1])
    server = Worker(f"grpc://127.0.0.1:{port}", middleware={"headers": HeadersFactory()})
    sys.stdout.write("READY\n")
    sys.stdout.flush()
    server.serve()


if __name__ == "__main__":
    main()
