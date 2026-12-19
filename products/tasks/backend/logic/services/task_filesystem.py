import shlex
from pathlib import Path

TASK_FILESYSTEM_SCRIPT = "/opt/posthog/task-filesystem.py"
TASK_FILESYSTEM_VERSION = "/tmp/workspace/.posthog/task-filesystem/version"
TASK_FILESYSTEM_LOCAL_SCRIPT = Path(__file__).resolve().parents[2] / "sandbox/images/task_filesystem.py"


def read_task_filesystem_script() -> bytes:
    return TASK_FILESYSTEM_LOCAL_SCRIPT.read_bytes()


def task_filesystem_command(command: str, *, inline: bool = False) -> str:
    script = ["-c", read_task_filesystem_script().decode()] if inline else [TASK_FILESYSTEM_SCRIPT]
    return shlex.join(["/usr/bin/python3", "-I", *script, "enter", "--", "/bin/bash", "-c", command])
