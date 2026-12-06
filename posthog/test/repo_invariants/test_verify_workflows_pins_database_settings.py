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
DATABASE_LOCATION = re.compile(
    r"(PG|DB|POSTGRES|CLICKHOUSE|DATABASE|RDS|SQL)\w*_(URL|URI|HOST|HOSTS|ADDR|ADDRESS|ENDPOINT|DSN)$"
    r"|^PG(HOST|HOSTADDR|SERVICE|SERVICEFILE)$"
)
NOT_DATABASES = {
    "AI_RESEARCH_REPLAY_DYNAMODB_ENDPOINT",
    "AI_RESEARCH_V4_DYNAMODB_ENDPOINT",
    "SESSION_RECORDING_DYNAMODB_ENDPOINT",
    "SES_SANDBOX_FROM_ADDRESS",
    "STREAMLIT_SANDBOX_CALLBACK_URL",
    "WORKFLOWS_SANDBOX_CAPS_VALKEY_HOST",
    "WORKFLOWS_SANDBOX_EMAIL_TEST_URL",
}


def _control_workflows():
    spec = importlib.util.spec_from_file_location("control_workflows", CONTROL_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _database_settings_read_by_the_stack() -> set[str]:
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
    return {name for name in names if DATABASE_LOCATION.search(name)} - NOT_DATABASES


def test_verify_workflows_launch_pins_every_database_setting() -> None:
    settings = _database_settings_read_by_the_stack()
    assert {"DATABASE_URL", "CYCLOTRON_NODE_DATABASE_URL", "CLICKHOUSE_HOST", "PGHOST"} <= settings

    shared = "postgres://shared-db.example.com:5432/posthog"
    launched_with = _control_workflows().pinned_env(dict.fromkeys(settings, shared))

    unpinned = sorted(name for name in settings if launched_with.get(name) == shared)
    assert not unpinned, (
        f"verify-workflows would launch its stack with {unpinned} taken from the shell. Make "
        "`is_database_setting` in .agents/skills/verifying-workflows/scripts/control_workflows.py cover them, "
        "or add a setting that names no database to NOT_DATABASES here."
    )
