#!/usr/bin/env python3

import os
import pwd
import sys
import stat
import select
import signal
import subprocess
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from typing import BinaryIO

import unittest

from django.test import override_settings

from parameterized import parameterized

LAUNCHER = Path(__file__).resolve().parents[1] / "celery_with_temporal_worker.py"

DRIVER = """
import importlib.util
import os
import signal
import sys

spec = importlib.util.spec_from_file_location("launcher", sys.argv[1])
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)

out_dir = sys.argv[2]
ready_fd, go_fd, worker_lifetime_fd = map(int, sys.argv[3:6])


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
        os.read(worker_lifetime_fd, 1)

    return run


workers = dict(spec.split(":") for spec in sys.argv[6:])
sys.exit(
    launcher.supervise(
        {name: worker(name, behaviour) for name, behaviour in workers.items()},
        resend_sigterm_to="temporal",
        resend_seconds=0.2,
        first_restart_delay=0.05,
        after_exit={"temporal": lambda: open(os.path.join(out_dir, "temporal-swept"), "a").close()},
    )
)
"""


class TestCeleryWithTemporalWorker(unittest.TestCase):
    @override_settings(KAFKA_BASE64_KEYS=True)
    def test_base64_kafka_workers_start_in_fresh_interpreters(self) -> None:
        self.assertEqual(run_path(str(LAUNCHER))["preload"](), set())

    def test_temporal_runtime_directories_have_private_worker_access(self) -> None:
        with TemporaryDirectory() as runtime_dir:
            parent = Path(runtime_dir)
            dirs = run_path(str(LAUNCHER))["prepare_temporal_dirs"](parent)
            supervisor_uid = os.getuid()
            worker_uid = pwd.getpwnam("nobody").pw_uid if supervisor_uid == 0 else supervisor_uid
            self.assertEqual(parent.stat().st_uid, supervisor_uid)
            self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o711 if supervisor_uid == 0 else 0o700)
            for directory in (dirs.metrics, dirs.home):
                self.assertEqual(directory.parent, parent)
                self.assertEqual(directory.stat().st_uid, worker_uid)
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def next_ready(self, ready: BinaryIO) -> str:
        readable, _, _ = select.select([ready], [], [], 10)
        self.assertTrue(readable, "no worker reported ready within 10 seconds")
        return ready.readline().decode().strip()

    def start(self, out_dir: str, **workers: str) -> tuple[subprocess.Popen[str], BinaryIO, int]:
        ready_read, ready_write = os.pipe()
        go_read, go_write = os.pipe()
        worker_lifetime_read, worker_lifetime_write = os.pipe()
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                DRIVER,
                str(LAUNCHER),
                out_dir,
                str(ready_write),
                str(go_read),
                str(worker_lifetime_read),
                *(f"{name}:{behaviour}" for name, behaviour in workers.items()),
            ],
            pass_fds=(ready_write, go_read, worker_lifetime_read),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        os.close(ready_write)
        os.close(go_read)
        os.close(worker_lifetime_read)
        ready = os.fdopen(ready_read, "rb", buffering=0)
        self.addCleanup(ready.close)
        self.addCleanup(os.close, go_write)
        self.addCleanup(self.stop_supervisor, process, worker_lifetime_write)
        self.assertEqual({self.next_ready(ready) for _ in workers}, set(workers))
        return process, ready, go_write

    def stop_supervisor(self, process: subprocess.Popen[str], worker_lifetime_write: int) -> None:
        try:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        finally:
            os.close(worker_lifetime_write)
            if process.stdout is not None:
                process.stdout.close()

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
            # The replacement starts only after the exited Temporal worker's leftovers are swept.
            self.assertTrue((Path(out_dir) / "temporal-swept").exists())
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
