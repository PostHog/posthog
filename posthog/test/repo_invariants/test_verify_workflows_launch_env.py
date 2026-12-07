import re
import subprocess
import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).parents[3]
CONTROL_SCRIPT = REPO_ROOT / ".agents" / "skills" / "verifying-workflows" / "scripts" / "control_workflows.py"
SOURCE_ROOTS = ("posthog/", "ee/", "products/", "common/", "nodejs/src/", "rust/")
ENV_READ = re.compile(
    r"(?:get_from_env|getenv|environ\.get|environ\[|env::var|envconfig\(\s*from\s*=|process\.env\.|process\.env\[)"
    r"\(?\s*[\"']?([A-Z][A-Z0-9_]+)"
)
NODE_CONFIG_KEY = re.compile(r"^\s+([A-Z][A-Z0-9_]+)\s*:", re.MULTILINE)
SERVICE_LOCATION = re.compile(
    r"_(URL|URI|URLS|HOST|HOSTS|ADDR|ADDRESS|ENDPOINT|ENDPOINTS|DSN|SERVERS|BROKER\w*|BOOTSTRAP\w*)$"
    r"|^PG(HOST|HOSTADDR|SERVICE|SERVICEFILE)$"
)


def _control_workflows():
    spec = importlib.util.spec_from_file_location("control_workflows", CONTROL_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _service_locations_read_by_the_stack() -> set[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "*.py", "*.ts", "*.rs"], cwd=REPO_ROOT, capture_output=True, check=True
    )
    names: set[str] = set()
    for path in listed.stdout.decode().split("\0"):
        if not path.startswith(SOURCE_ROOTS) or "/test" in path or not (REPO_ROOT / path).is_file():
            continue
        source = (REPO_ROOT / path).read_text(errors="replace")
        names.update(ENV_READ.findall(source))
        if path.startswith("nodejs/src/") and path.endswith("config.ts"):
            names.update(NODE_CONFIG_KEY.findall(source))
    return {name for name in names if SERVICE_LOCATION.search(name)}


def test_verify_workflows_launch_takes_no_service_location_from_the_shell() -> None:
    settings = _service_locations_read_by_the_stack()
    assert {"DATABASE_URL", "CLICKHOUSE_HOST", "KAFKA_HOSTS", "REDIS_URL", "OBJECT_STORAGE_ENDPOINT"} <= settings

    shared = "shared.example.com"
    launched_with = _control_workflows().launch_env(dict.fromkeys(settings, shared), {})

    passed = sorted(name for name in settings if launched_with.get(name) == shared)
    assert not passed, (
        f"verify-workflows would launch its stack with {passed} taken from the shell. Take them off "
        "PROCESS_SETTINGS and PROCESS_PREFIXES in .agents/skills/verifying-workflows/scripts/control_workflows.py."
    )
