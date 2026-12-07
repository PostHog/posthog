#!/usr/bin/env python3

import os
import sys
import select
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

import unittest

from parameterized import parameterized

LAUNCHER = Path(__file__).resolve().parents[1] / "celery_with_temporal_worker.py"

# Runs the launcher's supervise() with stand-in workers, so the test needs no Django. Each worker
# writes its name to the ready pipe once its SIGTERM handler is in place, and writes each SIGTERM
# it receives to its own file. A worker with a planned exit code waits for a byte on the go pipe.
DRIVER = """
import importlib.util
import os
import signal
import sys

spec = importlib.util.spec_from_file_location("launcher", sys.argv[1])
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)

out_dir, ready_fd, go_fd = sys.argv[2], int(sys.argv[3]), int(sys.argv[4])


def worker(name, behaviour):
    def run():
        terms = 0

        def on_sigterm(_sig, _frame):
            nonlocal terms
            terms += 1
            with open(os.path.join(out_dir, name), "a") as f:
                f.write("SIGTERM\\n")
            if behaviour != "stubborn" or terms == 2:
                os._exit(0)

        signal.signal(signal.SIGTERM, on_sigterm)
        os.write(ready_fd, f"{name}\\n".encode())
        if behaviour.startswith("exit="):
            os.read(go_fd, 1)
            return int(behaviour.removeprefix("exit="))
        while True:
            signal.pause()

    return run


workers = dict(spec.split(":") for spec in sys.argv[5:])
sys.exit(
    launcher.supervise(
        {name: worker(name, behaviour) for name, behaviour in workers.items()},
        resend_sigterm_to="temporal",
        resend_seconds=0.2,
        first_restart_delay=0.05,
    )
)
"""


class TestCeleryWithTemporalWorker(unittest.TestCase):
    def next_ready(self, ready: TextIO) -> str:
        readable, _, _ = select.select([ready], [], [], 10)
        self.assertTrue(readable, "no worker reported ready within 10 seconds")
        return ready.readline().strip()

    def start(self, out_dir: str, **workers: str) -> tuple[subprocess.Popen[str], TextIO, int]:
        ready_read, ready_write = os.pipe()
        go_read, go_write = os.pipe()
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                DRIVER,
                str(LAUNCHER),
                out_dir,
                str(ready_write),
                str(go_read),
                *(f"{name}:{behaviour}" for name, behaviour in workers.items()),
            ],
            pass_fds=(ready_write, go_read),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        os.close(ready_write)
        os.close(go_read)
        ready = os.fdopen(ready_read)
        self.addCleanup(ready.close)
        self.addCleanup(os.close, go_write)
        self.addCleanup(self.kill_if_running, process)
        self.assertEqual({self.next_ready(ready) for _ in workers}, set(workers))
        return process, ready, go_write

    def kill_if_running(self, process: subprocess.Popen[str]) -> None:
        if process.poll() is None:
            process.kill()

    def sigterms(self, out_dir: str, name: str) -> int:
        path = Path(out_dir) / name
        return len(path.read_text().splitlines()) if path.exists() else 0

    @parameterized.expand(
        [
            ("crash", "exit=3", "steady", {"temporal"}),
            ("clean exit", "exit=0", "steady", {"temporal"}),
            ("both down at once", "exit=1", "exit=1", {"temporal", "celery"}),
        ]
    )
    def test_a_worker_that_exits_is_restarted_and_the_other_keeps_running(
        self, _name: str, temporal: str, celery: str, restarted: set[str]
    ) -> None:
        with TemporaryDirectory() as out_dir:
            process, ready, go = self.start(out_dir, temporal=temporal, celery=celery)
            os.write(go, b"\n" * len(restarted))

            self.assertEqual({self.next_ready(ready) for _ in restarted}, restarted)
            for name in {"temporal", "celery"} - restarted:
                self.assertEqual(self.sigterms(out_dir, name), 0)

            process.send_signal(signal.SIGTERM)
            output, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, output)
            for name in ("temporal", "celery"):
                self.assertEqual(self.sigterms(out_dir, name), 1, output)

    def test_sigterm_stops_both_and_repeats_until_temporal_exits(self) -> None:
        with TemporaryDirectory() as out_dir:
            process, _, _ = self.start(out_dir, temporal="stubborn", celery="steady")
            process.send_signal(signal.SIGTERM)
            output, _ = process.communicate(timeout=10)

            self.assertEqual(process.returncode, 0, output)
            self.assertEqual(self.sigterms(out_dir, "celery"), 1, output)
            self.assertEqual(self.sigterms(out_dir, "temporal"), 2, output)


if __name__ == "__main__":
    unittest.main()
