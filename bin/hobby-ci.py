#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "python-digitalocean>=1.17.0",
#     "requests>=2.28.0",
#     "paramiko>=3.0.0",
# ]
# ///
# ruff: noqa: T201 allow print statements

import os
import re
import sys
import json
import time
import uuid
import shlex
import base64
import datetime
import subprocess
from dataclasses import dataclass

import urllib3
import requests
import digitalocean  # type: ignore

DOMAIN = os.getenv("HOBBY_DOMAIN", "posthog.cc")
FALLBACK_SIZE = "g-8vcpu-32gb"

# The most memory, in MiB, that the containers of a fresh Hobby install may use together once the
# smoke test has passed. Hobby has to fit on a small host. Each Python service loads the whole app,
# so one more process or one more import at startup costs hundreds of MiB. A change that needs more
# memory raises this number in the same pull request and says why in its description.
HOBBY_MEMORY_BUDGET_MIB = 11000
# A total below this means the measurement failed, because no working install is this small.
HOBBY_MEMORY_FLOOR_MIB = 2000

# The oldest, in days, that the Node image of a fresh Hobby install may be. CI builds that image
# from master many times a day, and an install asks for a moving tag to get the current build. An
# image older than this means the tag no longer moves, for example because CI stopped publishing
# to that registry, so every install runs old Node services beside a current web service.
# Only this image is checked. Other PostHog images are rebuilt when their own code changes, and a
# quiet service can be older than any limit without a fault.
HOBBY_NODE_IMAGE_MAX_AGE_DAYS = 14
HOBBY_NODE_IMAGE_NAME = "posthog-node"

# check_container_health sees only containers that docker ps lists, so it misses a service that never started.
HOBBY_REQUIRED_SERVICES = (
    "proxy",
    "web",
    "worker",
    "db",
    "redis7",
    "clickhouse",
    "kafka",
    "capture",
    "plugins",
    "ingestion-analytics-processor",
    "ingestion-heatmaps-processor",
    "ingestion-clientwarnings-processor",
    "ingestion-analytics-main-consumer",
    "ingestion-analytics-historical-consumer",
    "ingestion-analytics-overflow-consumer",
    "ingestion-heatmaps-consumer",
    "ingestion-clientwarnings-consumer",
    "ingestion-ai",
    "ingestion-error-tracking",
    "cymbal",
)
HOBBY_GEOIP_SERVICES = ("plugins", "ingestion-analytics-processor", "ingestion-ai", "ingestion-error-tracking")
# GeoIPService resolves the default '../share' path from the image's /code working directory.
HOBBY_MMDB_CHECK_SCRIPT = (
    "const {Reader} = require(require.resolve('@maxmind/geoip2-node', {paths: ['/code/nodejs']}));"
    "const path = process.env.MMDB_FILE_LOCATION || '../share/GeoLite2-City.mmdb';"
    "Reader.open(path).then((reader) => {"
    "const country = reader.city('8.8.8.8').country?.isoCode;"
    "if (!country) { throw new Error(`no country for 8.8.8.8 in ${path}`) }"
    "console.log(`${path} ${country}`);"
    "}).catch((error) => { console.error(error.message); process.exit(1) })"
)

# kafka-init in docker-compose.hobby.yml sets these on every start. Update both together.
HOBBY_KAFKA_CLUSTER_CONFIG = {"log_retention_ms": "86400000", "retention_bytes": "1073741824"}
HOBBY_KAFKA_TOPIC_CONFIG = {"personhog_updates": {"cleanup.policy": "compact,delete"}}

DOCKER_MEMORY_UNITS_IN_MIB = {"B": 1 / 1024**2, "KiB": 1 / 1024, "MiB": 1, "GiB": 1024}


def parse_docker_stats_memory(output: str) -> dict[str, float]:
    """Map container name to MiB, from `docker stats` lines such as `hobby-web-1 1.8GiB / 15.6GiB`."""
    usage: dict[str, float] = {}
    for line in output.strip().splitlines():
        name, used = line.split()[:2]
        match = re.fullmatch(r"([\d.]+)(B|KiB|MiB|GiB)", used)
        if not match:
            raise ValueError(f"Unrecognised docker stats memory value: {line!r}")
        usage[name] = float(match.group(1)) * DOCKER_MEMORY_UNITS_IN_MIB[match.group(2)]
    return usage


class HobbyTester:
    def __init__(
        self,
        token=None,
        name=None,
        region="sfo3",
        image="ubuntu-22-04-x64",
        size="s-8vcpu-16gb",
        branch=None,
        hostname=None,
        domain=DOMAIN,
        droplet_id=None,
        droplet=None,
        record_id=None,
        record=None,
        sha=None,
        pr_number=None,
        ssh_private_key=None,
    ):
        if not token:
            token = os.getenv("DIGITALOCEAN_TOKEN")
        self.token = token
        self.branch = branch
        self.sha = sha
        self.pr_number = pr_number

        self.name = name

        if not hostname:
            hostname = f"{name}.{DOMAIN}"
        self.hostname = hostname

        self.region = region
        self.image = image
        self.size = size

        self.domain = domain
        self.droplet = droplet
        if droplet_id:
            self.droplet = digitalocean.Droplet(token=self.token, id=droplet_id)
            self.droplet.load()

        self.record = record
        if record_id:
            self.record = digitalocean.Record(token=self.token, id=record_id)

        # SSH private key from secrets (DIGITALOCEAN_SSH_PRIVATE_KEY)
        # This key matches posthog-ci-cd registered in DigitalOcean
        self.ssh_private_key = ssh_private_key or os.environ.get("DIGITALOCEAN_SSH_PRIVATE_KEY")

        # Only build user_data if we don't already have a droplet (i.e., creating a new one)
        if not droplet_id:
            self.user_data = self._build_user_data()
        else:
            self.user_data = None

    def _get_wait_for_image_script(self):
        """Return bash script to wait for docker image on DockerHub with fallback to build.
        Returns a single-line bash command suitable for YAML runcmd.
        """
        # Use semicolons to chain commands on a single line
        # Simplified: just check if the commit SHA appears in the response (avoiding complex quote escaping)
        return (
            "WAIT_TIMEOUT=1200; "
            "WAIT_INTERVAL=30; "
            "END_TIME=$(($(date +%s) + WAIT_TIMEOUT)); "
            "IMAGE_FOUND=false; "
            "while [ $(date +%s) -lt $END_TIME ]; do "
            "  MINS_LEFT=$(( (END_TIME - $(date +%s)) / 60 )); "
            '  if curl -s "https://hub.docker.com/v2/repositories/posthog/posthog/tags/$CURRENT_COMMIT" | grep -q "$CURRENT_COMMIT"; then '
            '    echo "$LOG_PREFIX Docker image found on DockerHub"; '
            "    IMAGE_FOUND=true; "
            "    break; "
            "  fi; "
            '  echo "$LOG_PREFIX Image not yet available, checking again in 30s... ($MINS_LEFT mins remaining)"; '
            "  sleep $WAIT_INTERVAL; "
            "done; "
            'if [ "$IMAGE_FOUND" = false ]; then '
            '  echo "$LOG_PREFIX Image not found after 20 mins, building locally..."; '
            "  cd posthog; "
            "  docker build -t posthog/posthog:$CURRENT_COMMIT .; "
            "  cd ..; "
            "fi"
        )

    @staticmethod
    def _node_image_exists_command(tag):
        """Return a shell command that succeeds when GHCR has a posthog-node image with this tag.

        It uses curl, not `docker manifest inspect`, because a fresh droplet runs it before the
        installer installs Docker. A missing docker command would look the same as a missing tag.
        """
        repository = f"posthog/{HOBBY_NODE_IMAGE_NAME}"
        # The fresh install puts this command in a YAML list inside double quotes, where a backslash
        # must start one of YAML's own escapes. So the command contains no backslash, and it reads
        # the token with cut: the fourth field of {"token":"..."} split on double quotes.
        accept = ",".join(
            [
                "application/vnd.oci.image.index.v1+json",
                "application/vnd.docker.distribution.manifest.list.v2+json",
                "application/vnd.oci.image.manifest.v1+json",
                "application/vnd.docker.distribution.manifest.v2+json",
            ]
        )
        token = f"""$(curl -sf 'https://ghcr.io/token?scope=repository:{repository}:pull' | cut -d'"' -f4)"""
        return (
            f'curl -sf -o /dev/null -H "Accept:{accept}" -H "Authorization:Bearer {token}" '
            f"https://ghcr.io/v2/{repository}/manifests/{tag}"
        )

    def _get_node_image_fallback_script(self):
        """Return bash script to resolve the posthog-node image tag.

        ci-nodejs-container.yml tags images as pr-<number> for PRs, and builds one only for a non-draft PR that
        changes the Node code. Checks GHCR for that tag; if found, exports POSTHOG_NODE_TAG
        so the hobby-installer writes it to .env and docker-compose uses the branch image.
        Otherwise falls back to 'latest', the newest master build. check_node_image_age fails
        the smoke test when that fallback is an old image.
        """
        if self.pr_number and self.pr_number != "unknown":
            tag = f"pr-{self.pr_number}"
        else:
            tag = "$CURRENT_COMMIT"
        return (
            f"if {self._node_image_exists_command(tag)}; then "
            f"echo posthog-node image found on GHCR with tag {tag}; "
            f"export POSTHOG_NODE_TAG={tag}; "
            "else "
            "echo posthog-node image not found, using latest; "
            "export POSTHOG_NODE_TAG=latest; "
            "fi"
        )

    def _get_installer_commands(self):
        """Return cloud-init commands to obtain the hobby-installer binary.

        If INSTALLER_CHANGED is set (Go code was modified in this PR), build
        from the checked-out source so the e2e test validates the new code.
        Otherwise download the latest release to keep provisioning fast.
        """
        installer_changed = os.environ.get("INSTALLER_CHANGED", "false").lower() == "true"

        if installer_changed:
            return [
                'echo "$LOG_PREFIX Building hobby installer from source (installer code changed)..."',
                "curl -fsSL https://go.dev/dl/go1.24.0.linux-$(dpkg --print-architecture).tar.gz | tar -C /usr/local -xzf -",
                "export PATH=$PATH:/usr/local/go/bin",
                "export GOPATH=/tmp/go",
                "export GOCACHE=/tmp/go-cache",
                "cd posthog/bin/hobby-installer && go build -o /tmp/hobby-installer . && cd ../../..",
                "cp /tmp/hobby-installer hobby-installer",
                "chmod +x hobby-installer",
            ]

        return [
            'echo "$LOG_PREFIX Downloading hobby installer from GitHub releases..."',
            "curl -L https://github.com/PostHog/posthog/releases/download/hobby-latest/hobby-installer -o hobby-installer",
            "chmod +x hobby-installer",
        ]

    def _build_user_data(self):
        """Build cloud-init user_data script with SSH pubkey in cloud-config"""
        cloud_config = """#cloud-config
runcmd:
  - set -e
"""
        # Sanitize inputs to prevent command injection
        safe_sha = shlex.quote(self.sha) if self.sha else "unknown"
        safe_hostname = shlex.quote(self.hostname)

        # Smoke tests use a fresh hostname per run, so real ACME certs would blow through
        # Let's Encrypt's 50-certs-per-registered-domain/168h limit for posthog.cc. Point Caddy
        # at the LE staging directory. Preview instances keep real certs since humans browse them.
        preview_mode = os.environ.get("PREVIEW_MODE", "false").lower() == "true"
        tls_commands = (
            []
            if preview_mode
            else [
                'echo "$LOG_PREFIX Using Let\'s Encrypt staging directory for ACME (CI cert rate-limit avoidance)"',
                "export TLS_BLOCK='acme_ca https://acme-staging-v02.api.letsencrypt.org/directory'",
            ]
        )

        # Add runcmd commands with logging
        commands = [
            'LOG_PREFIX="[$(date +%Y-%m-%d_%H:%M:%S)]"',
            'echo "$LOG_PREFIX Cloud-init deployment starting"',
            "mkdir -p hobby",
            "cd hobby",
            'echo "$LOG_PREFIX Setting up needrestart config"',
            "sed -i \"s/#\\$nrconf{restart} = 'i';/\\$nrconf{restart} = 'a';/g\" /etc/needrestart/needrestart.conf",
            'echo "$LOG_PREFIX Cloning PostHog repository (shallow)"',
            "git init posthog",
            "cd posthog",
            "git remote add origin https://github.com/PostHog/posthog.git",
            f'echo "$LOG_PREFIX Fetching commit: {safe_sha}"',
            f"git fetch --depth 1 origin {safe_sha}",
            f'echo "$LOG_PREFIX Checking out commit: {safe_sha}"',
            "git checkout FETCH_HEAD",
            "CURRENT_COMMIT=$(git rev-parse HEAD)",
            'echo "$LOG_PREFIX Current commit: $CURRENT_COMMIT"',
            "cd ..",
            'echo "$LOG_PREFIX Waiting for docker image to be available on DockerHub..."',
            self._get_wait_for_image_script(),
            self._get_node_image_fallback_script(),
            *self._get_installer_commands(),
            *tls_commands,
            'echo "$LOG_PREFIX Starting hobby installer (CI mode)"',
            f"./hobby-installer --ci --domain {safe_hostname} --version $CURRENT_COMMIT",
            "DEPLOY_EXIT=$?",
            'echo "$LOG_PREFIX Hobby installer exited with code: $DEPLOY_EXIT"',
            "exit $DEPLOY_EXIT",
        ]

        for cmd in commands:
            # YAML needs quotes around commands containing colons to avoid parsing as dict
            if ":" in cmd:
                # Escape inner quotes for YAML
                escaped_cmd = cmd.replace('"', '\\"')
                cloud_config += f'  - "{escaped_cmd}"\n'
            else:
                cloud_config += f"  - {cmd}\n"

        return cloud_config

    def block_until_droplet_is_started(self, timeout_minutes=10):
        if not self.droplet:
            return
        actions = self.droplet.get_actions()
        deadline = datetime.datetime.now() + datetime.timedelta(minutes=timeout_minutes)
        up = False
        while not up:
            if datetime.datetime.now() > deadline:
                raise TimeoutError(f"Droplet did not boot within {timeout_minutes} minutes")
            for action in actions:
                action.load()
                if action.status == "completed":
                    up = True
                    print(action.status)
                else:
                    print("Droplet not booted yet - waiting a bit", flush=True)
                    time.sleep(5)

    def get_public_ip(self, timeout_minutes=5):
        if not self.droplet:
            return
        ip = None
        deadline = datetime.datetime.now() + datetime.timedelta(minutes=timeout_minutes)
        while not ip:
            if datetime.datetime.now() > deadline:
                raise TimeoutError(f"Droplet did not get a public IP within {timeout_minutes} minutes")
            time.sleep(1)
            self.droplet.load()
            ip = self.droplet.ip_address
        print(f"Public IP found: {ip}")  # type: ignore
        return ip

    def create_droplet(self, ssh_enabled=False):
        keys = None
        if ssh_enabled:
            manager = digitalocean.Manager(token=self.token)
            keys = manager.get_all_sshkeys()

        # Build tags with branch, SHA, and PR info
        tags = ["ci", "ci-hobby"]
        if self.branch:
            # Sanitize branch name for tags (alphanumeric, hyphens, underscores only)
            safe_branch = self.branch.replace("/", "-").replace("_", "-")[:63]
            tags.append(f"branch:{safe_branch}")
        if self.sha:
            tags.append(f"sha:{self.sha[:7]}")
        if self.pr_number and self.pr_number != "unknown":
            tags.append(f"pr:{self.pr_number}")

        # Fallback candidates: try larger sizes first (PostHog needs ≥16 GB RAM),
        # then fall back across regions. sfo3 has had capacity issues since ~Mar 17 2026.
        fallback_candidates = list(
            dict.fromkeys(
                [
                    (self.region, FALLBACK_SIZE),
                    (self.region, self.size),
                    ("nyc3", FALLBACK_SIZE),
                    ("nyc3", self.size),
                    ("ams3", FALLBACK_SIZE),
                    ("ams3", self.size),
                ]
            )
        )

        last_error = None
        for region, size in fallback_candidates:
            print(f"Attempting droplet creation: region={region}, size={size}")
            droplet = digitalocean.Droplet(
                token=self.token,
                name=self.name,
                region=region,
                image=self.image,
                size_slug=size,
                user_data=self.user_data,
                ssh_keys=keys,
                tags=tags,
            )
            try:
                droplet.create()
                if region != self.region or size != self.size:
                    print(f"Droplet created with fallback: region={region}, size={size}")
                self.region = region
                self.size = size
                self.droplet = droplet
                return self.droplet
            except digitalocean.DataReadError as e:
                err_lower = str(e).lower()
                if "not available in this region" not in err_lower and "size is unavailable" not in err_lower:
                    raise
                print(f"Droplet creation failed (region={region}, size={size}): {e}")
                last_error = e

        raise RuntimeError(f"Droplet creation failed for all region/size combinations. Last error: {last_error}")

    def get_droplet_info(self):
        """Fetch droplet information from DigitalOcean API for debugging"""
        if not self.droplet or not self.token:
            return None
        try:
            self.droplet.load()
            return {
                "id": self.droplet.id,
                "name": self.droplet.name,
                "status": self.droplet.status,
                "ip": self.droplet.ip_address,
                "memory": self.droplet.memory,
                "vcpus": self.droplet.vcpus,
                "disk": self.droplet.disk,
                "created_at": self.droplet.created_at,
            }
        except Exception as e:
            print(f"Could not fetch droplet info: {e}")
            return None

    def run_ssh_command(self, command, timeout=60):
        """Execute a command on the droplet via SSH"""
        if not self.droplet or not self.ssh_private_key:
            raise ValueError("Droplet or SSH key not configured")

        import io

        import paramiko

        try:
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

            # Load private key from string (try Ed25519 first, then RSA)
            try:
                key = paramiko.Ed25519Key.from_private_key(io.StringIO(self.ssh_private_key))
            except paramiko.SSHException:
                key = paramiko.RSAKey.from_private_key(io.StringIO(self.ssh_private_key))

            # Connect to droplet
            client.connect(hostname=self.droplet.ip_address, username="root", pkey=key, timeout=timeout)

            # Execute command
            stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
            exit_status = stdout.channel.recv_exit_status()

            stdout_text = stdout.read().decode("utf-8")
            stderr_text = stderr.read().decode("utf-8")

            client.close()

            return {"exit_code": exit_status, "stdout": stdout_text, "stderr": stderr_text}
        except Exception as e:
            return {"exit_code": -1, "stdout": "", "stderr": f"SSH command failed: {str(e)}"}

    def upload_file(self, local_path: str, remote_path: str, timeout: int = 30) -> None:
        """Upload a local file to the droplet via SFTP."""
        if not self.droplet or not self.ssh_private_key:
            raise ValueError("Droplet or SSH key not configured")

        import io

        import paramiko

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        try:
            key = paramiko.Ed25519Key.from_private_key(io.StringIO(self.ssh_private_key))
        except paramiko.SSHException:
            key = paramiko.RSAKey.from_private_key(io.StringIO(self.ssh_private_key))

        client.connect(hostname=self.droplet.ip_address, username="root", pkey=key, timeout=timeout)
        sftp = client.open_sftp()
        sftp.put(local_path, remote_path)
        sftp.close()
        client.close()

    def generate_demo_data(self):
        """Generate demo data on the droplet."""
        if not self.droplet or not self.ssh_private_key:
            print("❌ Cannot generate demo data: missing droplet or SSH key", flush=True)
            return False

        print("🎲 Generating demo data (this may take a few minutes)...", flush=True)

        result = self.run_ssh_command(
            "cd /hobby && sudo -E docker-compose -f docker-compose.yml exec -T web python manage.py generate_demo_data",
            timeout=600,
        )

        if result["exit_code"] == 0:
            print("✅ Demo data generated", flush=True)
            return True

        print(f"❌ Demo data generation failed (exit {result['exit_code']})", flush=True)
        if result["stderr"]:
            print(f"   Error: {result['stderr']}", flush=True)
        return False

    def smoke_test_ingestion(self, timeout_seconds=180, poll_interval=10):
        if not self.droplet:
            return False, "No droplet configured"
        if not self.ssh_private_key:
            return False, "No SSH key configured"

        # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
        base_url = f"http://{self.droplet.ip_address}"

        # The signup wizard gates on these keys from /_preflight, so they must
        # report true once the stack is healthy (regression test for
        # https://github.com/PostHog/posthog/issues/57899 and siblings).
        preflight_required_keys = [
            "django",
            "redis",
            "plugins",
            "celery",
            "clickhouse",
            "kafka",
            "db",
            "object_storage",
        ]
        print("🩺 Checking /_preflight reports healthy...", flush=True)
        preflight_deadline = time.time() + timeout_seconds
        last_preflight_detail = ""
        while time.time() < preflight_deadline:
            try:
                preflight_resp = requests.get(
                    f"{base_url}/_preflight",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                    timeout=10,
                )
                if preflight_resp.status_code == 200:
                    failing_keys = [key for key in preflight_required_keys if not preflight_resp.json().get(key)]
                    if not failing_keys:
                        print("✅ Preflight reports all services healthy", flush=True)
                        break
                    last_preflight_detail = f"failing keys: {', '.join(failing_keys)}"
                else:
                    last_preflight_detail = f"HTTP {preflight_resp.status_code}"
            except Exception as e:
                last_preflight_detail = f"{type(e).__name__}: {e}"
            print(f"   Preflight not healthy yet ({last_preflight_detail})", flush=True)
            time.sleep(poll_interval)
        else:
            return False, f"Preflight never reported healthy within {timeout_seconds}s ({last_preflight_detail})"

        services_error = self.check_required_services(timeout_seconds, poll_interval)
        if services_error:
            return False, services_error

        temporal_error = self.check_temporal_worker()
        if temporal_error:
            return False, temporal_error

        mmdb_error = self.check_mmdb_loads()
        if mmdb_error:
            return False, mmdb_error

        kafka_config_error = self.check_kafka_config()
        if kafka_config_error:
            return False, kafka_config_error

        print("📝 Creating test user and fetching API keys via Django shell...", flush=True)
        script_path = os.path.join(os.path.dirname(__file__), "hobby-ci-setup-user.py")
        remote_script = "/tmp/hobby-ci-setup-user.py"
        try:
            self.upload_file(script_path, remote_script)
        except Exception as e:
            return False, f"Failed to upload setup script: {e}"

        cp_result = self.run_ssh_command(f"docker cp {remote_script} hobby-web-1:/tmp/setup.py", timeout=15)
        if cp_result["exit_code"] != 0:
            return False, f"Failed to copy setup script to container: {cp_result['stderr'][:200]}"
        result = self.run_ssh_command(
            "cd /hobby && sudo -E docker-compose -f docker-compose.yml exec -T web bash -c 'PYTHONPATH=/code:/python-runtime python /tmp/setup.py'",
            timeout=60,
        )
        if result["exit_code"] != 0:
            return (
                False,
                f"User setup failed (exit {result['exit_code']}): stderr={result['stderr'][:2000]} stdout={result['stdout'][:2000]}",
            )

        output_line = [line for line in result["stdout"].strip().split("\n") if "|||" in line]
        if not output_line:
            return False, f"Could not parse API keys from output: {result['stdout'][:200]}"
        project_api_token, personal_api_key = output_line[-1].split("|||")
        headers = {"Authorization": f"Bearer {personal_api_key}"}

        flag_error = self._smoke_test_feature_flag(base_url, project_api_token, headers, timeout_seconds, poll_interval)
        if flag_error:
            return False, flag_error

        capture_id = str(uuid.uuid4())
        exception_value = f"hobby_ci_error_smoke_test_{time.time_ns()}"
        error_date_from = datetime.datetime.now(datetime.UTC).isoformat()
        events = [
            {
                "event": "hobby_ci_smoke_test",
                "properties": {"source": "hobby-ci", "capture_id": capture_id},
            },
            {
                "event": "$exception",
                "properties": {
                    "source": "hobby-ci",
                    "capture_id": capture_id,
                    "$exception_list": [
                        {
                            "type": "HobbyCISmokeTestError",
                            "value": exception_value,
                            "mechanism": {"handled": True, "synthetic": True},
                            "stacktrace": {"type": "raw", "frames": []},
                        }
                    ],
                },
            },
        ]
        for event in events:
            print(f"📤 Sending test event '{event['event']}'...", flush=True)
            try:
                capture_resp = requests.post(
                    f"{base_url}/capture/",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                    json={"api_key": project_api_token, "distinct_id": "ci-test-user", **event},
                    timeout=30,
                )
            except requests.RequestException as e:
                return False, f"Capture request failed for {event['event']}: {e}"
            if capture_resp.status_code != 200:
                return (
                    False,
                    f"Capture failed for {event['event']}: HTTP {capture_resp.status_code} - {capture_resp.text[:200]}",
                )

        # Legacy capture above and capture v1 here both stay covered while SDKs on both are supported.
        v1_event = {"event": "hobby_ci_smoke_test_v1", "properties": {"source": "hobby-ci", "capture_id": capture_id}}
        v1_error = self._capture_v1_event(base_url, project_api_token, v1_event)
        if v1_error:
            return False, v1_error
        events.append(v1_event)

        print(f"⏳ Polling for events (timeout {timeout_seconds}s)...", flush=True)
        deadline = time.time() + timeout_seconds
        attempt = 0
        pending_event_names = {event["event"] for event in events}
        while time.time() < deadline:
            attempt += 1
            for event_name in pending_event_names.copy():
                try:
                    events_resp = requests.get(
                        f"{base_url}/api/projects/@current/events/",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                        params={"event": event_name},
                        headers=headers,
                        timeout=10,
                    )
                    if events_resp.status_code == 200:
                        results = events_resp.json().get("results", [])
                        if any(result.get("properties", {}).get("capture_id") == capture_id for result in results):
                            pending_event_names.remove(event_name)
                            print(f"✅ Event '{event_name}' found after {attempt} poll(s)", flush=True)
                        else:
                            print(f"   Poll {attempt}: '{event_name}' not found yet", flush=True)
                    else:
                        print(f"   Poll {attempt}: '{event_name}' returned HTTP {events_resp.status_code}", flush=True)
                except Exception as e:
                    print(f"   Poll {attempt}: '{event_name}' returned {type(e).__name__}", flush=True)
            if not pending_event_names:
                break
            time.sleep(poll_interval)

        if pending_event_names:
            missing_events = ", ".join(sorted(pending_event_names))
            return False, f"Events did not appear within {timeout_seconds}s ({attempt} polls): {missing_events}"

        internal_capture_error = self._smoke_test_internal_capture(base_url, headers, timeout_seconds, poll_interval)
        if internal_capture_error:
            return False, internal_capture_error

        log_body = f"hobby_ci_log_smoke_test_{time.time_ns()}"
        log_date_from = datetime.datetime.now(datetime.UTC).isoformat()
        print("📤 Sending test log...", flush=True)
        try:
            capture_resp = requests.post(
                f"{base_url}/i/v1/logs",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                params={"token": project_api_token},
                json={
                    "resourceLogs": [
                        {
                            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "hobby-ci"}}]},
                            "scopeLogs": [
                                {
                                    "scope": {"name": "hobby-ci"},
                                    "logRecords": [
                                        {
                                            "timeUnixNano": str(time.time_ns()),
                                            "severityText": "INFO",
                                            "severityNumber": 9,
                                            "body": {"stringValue": log_body},
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                },
                timeout=30,
            )
        except requests.RequestException as e:
            return False, f"Log capture request failed: {e}"
        if capture_resp.status_code != 200:
            return False, f"Log capture failed: HTTP {capture_resp.status_code} - {capture_resp.text[:200]}"

        print(f"⏳ Polling for log (timeout {timeout_seconds}s)...", flush=True)
        deadline = time.time() + timeout_seconds
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            try:
                logs_resp = requests.post(
                    f"{base_url}/api/projects/@current/logs/query",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                    json={
                        "query": {
                            "dateRange": {"date_from": log_date_from},
                            "searchTerm": log_body,
                            "limit": 1,
                        }
                    },
                    headers=headers,
                    timeout=10,
                )
                if logs_resp.status_code == 200:
                    results = logs_resp.json().get("results", [])
                    if results:
                        print(f"✅ Log found after {attempt} poll(s)", flush=True)
                        break
                    print(f"   Poll {attempt}: no logs yet", flush=True)
                else:
                    print(f"   Poll {attempt}: HTTP {logs_resp.status_code}", flush=True)
            except Exception as e:
                print(f"   Poll {attempt}: {type(e).__name__}", flush=True)
            time.sleep(poll_interval)
        else:
            return False, f"Log did not appear within {timeout_seconds}s ({attempt} polls)"

        print(f"⏳ Polling for error tracking issue (timeout {timeout_seconds}s)...", flush=True)
        deadline = time.time() + timeout_seconds
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            try:
                issues_resp = requests.post(
                    f"{base_url}/api/projects/@current/error_tracking/query/issues",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                    json={
                        "status": "all",
                        "filterTestAccounts": False,
                        "dateRange": {"date_from": error_date_from},
                        "searchQuery": exception_value,
                        "limit": 1,
                    },
                    headers=headers,
                    timeout=10,
                )
                if issues_resp.status_code == 200:
                    results = issues_resp.json().get("results", [])
                    if results:
                        print(f"✅ Error tracking issue found after {attempt} poll(s)", flush=True)
                        break
                    print(f"   Poll {attempt}: no error tracking issue yet", flush=True)
                else:
                    print(f"   Poll {attempt}: HTTP {issues_resp.status_code}", flush=True)
            except Exception as e:
                print(f"   Poll {attempt}: {type(e).__name__}", flush=True)
            time.sleep(poll_interval)
        else:
            return False, f"Error tracking issue did not appear within {timeout_seconds}s ({attempt} polls)"

        session_id = str(uuid.uuid4())
        snapshot_timestamp = int(time.time() * 1000)
        print("📤 Sending test session recording...", flush=True)
        try:
            replay_resp = requests.post(
                f"{base_url}/s/",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                json=[
                    {
                        "token": project_api_token,
                        "event": "$snapshot",
                        "distinct_id": "hobby-ci-replay-user",
                        "$session_id": session_id,
                        "properties": {
                            "$session_id": session_id,
                            "$window_id": str(uuid.uuid4()),
                            "$snapshot_source": "web",
                            "$snapshot_data": [
                                {
                                    "type": 4,
                                    "timestamp": snapshot_timestamp,
                                    "data": {
                                        "href": "https://example.com/hobby-ci",
                                        "width": 1280,
                                        "height": 720,
                                    },
                                },
                                {
                                    "type": 2,
                                    "timestamp": snapshot_timestamp + 1_000,
                                    "data": {
                                        "source": 1,
                                        "snapshot": {"html": "<html><body>Hobby CI</body></html>"},
                                    },
                                },
                                {
                                    "type": 3,
                                    "timestamp": snapshot_timestamp + 2_000,
                                    "data": {
                                        "source": 2,
                                        "mutations": [{"type": "characterData", "id": 1}],
                                    },
                                },
                            ],
                        },
                    }
                ],
                timeout=30,
            )
        except requests.RequestException as e:
            return False, f"Session recording capture request failed: {e}"
        if replay_resp.status_code != 200:
            return False, f"Session recording capture failed: HTTP {replay_resp.status_code} - {replay_resp.text[:200]}"

        print(f"⏳ Polling for session recording (timeout {timeout_seconds}s)...", flush=True)
        deadline = time.time() + timeout_seconds
        attempt = 0
        replay_found = False
        while time.time() < deadline:
            attempt += 1
            try:
                recordings_resp = requests.get(
                    f"{base_url}/api/projects/@current/session_recordings",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                    params={"session_ids": json.dumps([session_id]), "date_from": "-1d"},
                    headers=headers,
                    timeout=10,
                )
                if recordings_resp.status_code == 200:
                    results = recordings_resp.json().get("results", [])
                    if any(recording.get("id") == session_id for recording in results):
                        print(f"✅ Session recording found after {attempt} poll(s)", flush=True)
                        replay_found = True
                        break
                    print(f"   Poll {attempt}: no session recording yet", flush=True)
                else:
                    print(f"   Poll {attempt}: HTTP {recordings_resp.status_code}", flush=True)
            except Exception as e:
                print(f"   Poll {attempt}: {type(e).__name__}", flush=True)
            time.sleep(poll_interval)

        if not replay_found:
            return False, f"Session recording did not appear within {timeout_seconds}s ({attempt} polls)"

        trace_id = uuid.uuid4().hex
        span_id = uuid.uuid4().hex[:16]
        date_from = datetime.datetime.now(datetime.UTC).isoformat()
        start_time_ns = time.time_ns()
        print("📤 Sending test trace...", flush=True)
        try:
            trace_resp = requests.post(
                f"{base_url}/i/v1/traces",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                params={"token": project_api_token},
                json={
                    "resourceSpans": [
                        {
                            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "hobby-ci"}}]},
                            "scopeSpans": [
                                {
                                    "scope": {"name": "hobby-ci"},
                                    "spans": [
                                        {
                                            "traceId": trace_id,
                                            "spanId": span_id,
                                            "name": "hobby-ci-smoke-test",
                                            "kind": 1,
                                            "startTimeUnixNano": str(start_time_ns),
                                            "endTimeUnixNano": str(start_time_ns + 1_000_000),
                                            "status": {"code": 1},
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                },
                timeout=30,
            )
        except requests.RequestException as e:
            return False, f"Trace capture request failed: {e}"
        if trace_resp.status_code != 200:
            return False, f"Trace capture failed: HTTP {trace_resp.status_code} - {trace_resp.text[:200]}"

        print(f"⏳ Polling for trace (timeout {timeout_seconds}s)...", flush=True)
        deadline = time.time() + timeout_seconds
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            try:
                query_resp = requests.post(
                    f"{base_url}/api/projects/@current/tracing/spans/query",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                    json={"query": {"dateRange": {"date_from": date_from}, "traceId": trace_id, "limit": 1}},
                    headers=headers,
                    timeout=10,
                )
                if query_resp.status_code == 200 and query_resp.json().get("results", []):
                    print(f"✅ Trace found after {attempt} poll(s)", flush=True)
                    return (
                        True,
                        "Preflight healthy; required services running; Temporal workflow completed; MMDB loaded; Kafka retention set; feature flag evaluated; events, person property set through internal capture, log, exception issue, session recording, and trace ingested successfully",
                    )
                if query_resp.status_code != 200:
                    print(f"   Poll {attempt}: trace HTTP {query_resp.status_code}", flush=True)
                else:
                    print(f"   Poll {attempt}: trace pending", flush=True)
            except Exception as e:
                print(f"   Poll {attempt}: {type(e).__name__}", flush=True)
            time.sleep(poll_interval)

        return False, f"Trace did not appear within {timeout_seconds}s ({attempt} polls)"

    def _capture_v1_event(self, base_url: str, project_api_token: str, event: dict) -> str | None:
        """Send one event through the public capture v1 endpoint and require capture to store it."""
        print(f"📤 Sending test event '{event['event']}' through capture v1...", flush=True)
        event_uuid = str(uuid.uuid4())
        sent_at = datetime.datetime.now(datetime.UTC).isoformat(timespec="milliseconds")
        try:
            response = requests.post(
                f"{base_url}/i/v1/analytics/events",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                json={
                    "created_at": sent_at,
                    "batch": [{"uuid": event_uuid, "distinct_id": "ci-test-user", "timestamp": sent_at, **event}],
                },
                headers={
                    "Authorization": f"Bearer {project_api_token}",
                    "PostHog-Sdk-Info": "posthog-hobby-ci/1.0",
                    "PostHog-Attempt": "1",
                    "PostHog-Request-Id": str(uuid.uuid4()),
                    "PostHog-Request-Timestamp": sent_at,
                },
                timeout=30,
            )
        except requests.RequestException as e:
            return f"Capture v1 request failed for {event['event']}: {e}"
        if response.status_code != 200:
            return f"Capture v1 failed for {event['event']}: HTTP {response.status_code} - {response.text[:200]}"
        try:
            result = response.json()["results"][event_uuid]["result"]
        except (ValueError, KeyError, TypeError):
            result = None
        if result not in ("ok", "warning"):
            return f"Capture v1 did not store {event['event']}: {response.text[:200]}"
        return None

    def check_required_services(self, timeout_seconds: int, poll_interval: int) -> str | None:
        """Return an error naming each required service without a running container at the deadline, or None."""
        print("🐳 Checking required services are running...", flush=True)
        deadline = time.time() + timeout_seconds
        while True:
            result = self.run_ssh_command("docker ps --filter status=running --format '{{.Names}}'", timeout=30)
            if result["exit_code"] != 0:
                problem = f"Could not list running containers: {result['stderr'][:200]}"
            else:
                running = {
                    match.group(1)
                    for name in result["stdout"].split()
                    if (match := re.match(r"^hobby-(.+)-\d+$", name.strip()))
                }
                missing = [service for service in HOBBY_REQUIRED_SERVICES if service not in running]
                if not missing:
                    print(f"✅ All {len(HOBBY_REQUIRED_SERVICES)} required services running", flush=True)
                    return None
                problem = f"Required services are not running: {', '.join(missing)}"
            if time.time() >= deadline:
                return f"{problem} (after {timeout_seconds}s)"
            print(f"   {problem}", flush=True)
            time.sleep(poll_interval)

    def check_temporal_worker(self) -> str | None:
        print("Checking the Temporal worker...", flush=True)
        inputs = shlex.quote(json.dumps({"wait_for": 0.1}))
        result = self.run_ssh_command(
            "cd /hobby && docker-compose exec -T worker timeout -k 5 90 "
            f"python3 manage.py execute_temporal_workflow wait {inputs} --temporal-host temporal --max-attempts 1",
            timeout=100,
        )
        if result["exit_code"] != 0:
            return f"Temporal workflow did not complete: {result['stderr'][:200]}"
        print("Temporal worker completed the test workflow", flush=True)
        return None

    def check_mmdb_loads(self) -> str | None:
        """Return an error naming each GeoIP service that cannot open the MMDB, or None."""
        print("🌎 Checking GeoIP services can load the MMDB...", flush=True)
        failures = []
        for service in HOBBY_GEOIP_SERVICES:
            result = self.run_ssh_command(
                f"docker exec hobby-{service}-1 node -e {shlex.quote(HOBBY_MMDB_CHECK_SCRIPT)}",
                timeout=60,
            )
            if result["exit_code"] != 0:
                failures.append(f"{service}: {(result['stderr'] or result['stdout']).strip()[:200]}")
            else:
                print(f"   {service}: {result['stdout'].strip()}", flush=True)
        if failures:
            return f"MMDB could not be loaded: {'; '.join(failures)}"
        print("✅ MMDB loads in every GeoIP service", flush=True)
        return None

    @staticmethod
    def _smoke_test_internal_capture(
        base_url: str, headers: dict[str, str], timeout_seconds: int, poll_interval: int
    ) -> str | None:
        # Django writes person properties through capture_internal, so this fails when CAPTURE_INTERNAL_URL is wrong.
        persons_url = f"{base_url}/api/projects/@current/persons/"  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
        key = "hobby_ci_internal_capture"
        value = f"hobby_ci_internal_capture_{time.time_ns()}"

        def find_person() -> dict | None:
            try:
                resp = requests.get(persons_url, params={"distinct_id": "ci-test-user"}, headers=headers, timeout=10)
            except requests.RequestException:
                return None
            results = resp.json().get("results", []) if resp.status_code == 200 else []
            return results[0] if results else None

        print("👤 Setting a person property through internal capture...", flush=True)
        deadline = time.time() + timeout_seconds
        person = find_person()
        while person is None and time.time() < deadline:
            time.sleep(poll_interval)
            person = find_person()
        if person is None:
            return f"Person 'ci-test-user' did not appear within {timeout_seconds}s"

        try:
            update_resp = requests.post(
                f"{persons_url}{person.get('uuid') or person['id']}/update_property/",
                json={"key": key, "value": value},
                headers=headers,
                timeout=30,
            )
        except requests.RequestException as e:
            return f"Person property update request failed: {e}"
        if update_resp.status_code != 202:
            return f"Person property update failed: HTTP {update_resp.status_code} - {update_resp.text[:200]}"

        attempt = 0
        while time.time() < deadline:
            attempt += 1
            person = find_person()
            if person and person.get("properties", {}).get(key) == value:
                print(f"✅ Person property found after {attempt} poll(s)", flush=True)
                return None
            print(f"   Poll {attempt}: person property not set yet", flush=True)
            time.sleep(poll_interval)
        return (
            f"Person property set through internal capture did not appear within {timeout_seconds}s ({attempt} polls)"
        )

    @staticmethod
    def _smoke_test_feature_flag(
        base_url: str, project_api_token: str, headers: dict[str, str], timeout_seconds: int, poll_interval: int
    ) -> str | None:
        flag_key = f"hobby-ci-smoke-test-{time.time_ns()}"
        distinct_id = f"hobby-ci-flags-{uuid.uuid4()}"

        print(f"🚩 Creating feature flag '{flag_key}'...", flush=True)
        try:
            create_resp = requests.post(
                f"{base_url}/api/projects/@current/feature_flags/",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                json={"key": flag_key, "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]}},
                headers=headers,
                timeout=30,
            )
            flag_id = create_resp.json()["id"] if create_resp.status_code == 201 else None
        except Exception as e:
            return f"Feature flag create request failed: {type(e).__name__}: {e}"
        if flag_id is None:
            return f"Feature flag create failed: HTTP {create_resp.status_code} - {create_resp.text[:200]}"

        print(f"⏳ Polling /flags for the new flag (timeout {timeout_seconds}s)...", flush=True)
        deadline = time.time() + timeout_seconds
        attempt = 0
        flag_enabled = False
        while time.time() < deadline:
            attempt += 1
            try:
                flags_resp = requests.post(
                    f"{base_url}/flags/",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                    params={"v": 2},
                    json={"token": project_api_token, "distinct_id": distinct_id},
                    timeout=10,
                )
                if flags_resp.status_code == 200 and flags_resp.json().get("flags", {}).get(flag_key, {}).get(
                    "enabled"
                ):
                    print(f"✅ /flags returned the flag as enabled after {attempt} poll(s)", flush=True)
                    flag_enabled = True
                    break
                print(f"   Poll {attempt}: /flags HTTP {flags_resp.status_code}, flag not enabled yet", flush=True)
            except Exception as e:
                print(f"   Poll {attempt}: /flags returned {type(e).__name__}", flush=True)
            time.sleep(poll_interval)
        if not flag_enabled:
            return f"/flags did not return the flag as enabled within {timeout_seconds}s ({attempt} polls)"

        print("🚩 Running the flag's test evaluation...", flush=True)
        try:
            test_resp = requests.post(
                f"{base_url}/api/projects/@current/feature_flags/{flag_id}/test_evaluation/",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                json={"distinct_id": distinct_id},
                headers=headers,
                timeout=30,
            )
            evaluated_true = test_resp.status_code == 200 and test_resp.json().get("result") is True
        except Exception as e:
            return f"Feature flag test evaluation request failed: {type(e).__name__}: {e}"
        if not evaluated_true:
            return f"Feature flag test evaluation failed: HTTP {test_resp.status_code} - {test_resp.text[:200]}"
        print("✅ Test evaluation returned true", flush=True)
        return None

    def check_kafka_config(self) -> str | None:
        """Return an error naming each Redpanda setting that differs from what kafka-init sets, or None."""
        print("🗄️ Checking Redpanda retention and topic config...", flush=True)
        problems = []
        for key, expected in HOBBY_KAFKA_CLUSTER_CONFIG.items():
            result = self.run_ssh_command(f"docker exec hobby-kafka-1 rpk cluster config get {key}", timeout=30)
            actual = result["stdout"].strip() if result["exit_code"] == 0 else f"error: {result['stderr'][:200]}"
            if actual != expected:
                problems.append(f"cluster {key} is {actual!r}, expected {expected!r}")
        for topic, expected_config in HOBBY_KAFKA_TOPIC_CONFIG.items():
            result = self.run_ssh_command(
                f"docker exec hobby-kafka-1 rpk topic describe {topic} --print-configs", timeout=30
            )
            if result["exit_code"] != 0:
                problems.append(f"could not describe topic {topic}: {result['stderr'][:200]}")
                continue
            actual_config = dict(line.split()[:2] for line in result["stdout"].splitlines() if len(line.split()) >= 2)
            for key, expected in expected_config.items():
                if actual_config.get(key) != expected:
                    problems.append(f"topic {topic} {key} is {actual_config.get(key)!r}, expected {expected!r}")
        if problems:
            return "Redpanda config differs from kafka-init: " + "; ".join(problems)
        print("✅ Redpanda retention and topic config match kafka-init", flush=True)
        return None

    def check_memory_budget(self, budget_mib=HOBBY_MEMORY_BUDGET_MIB):
        output = self.run_command_on_droplet("docker stats --no-stream --format '{{.Name}} {{.MemUsage}}'", timeout=120)
        if not output:
            return False, "Could not read container memory from the droplet"

        usage = parse_docker_stats_memory(output)
        for name, mib in sorted(usage.items(), key=lambda item: item[1], reverse=True):
            print(f"  {mib:8.0f} MiB  {name}", flush=True)

        total_mib = sum(usage.values())
        if total_mib < HOBBY_MEMORY_FLOOR_MIB:
            return False, f"Containers report {total_mib:.0f} MiB in total, which is too low to be a real reading"
        if total_mib > budget_mib:
            return False, (
                f"Containers use {total_mib:.0f} MiB, over the {budget_mib} MiB budget. "
                "The list above shows which container grew. If the change needs the memory, raise "
                "HOBBY_MEMORY_BUDGET_MIB in bin/hobby-ci.py in the same pull request and say why."
            )
        return True, f"Containers use {total_mib:.0f} MiB of the {budget_mib} MiB budget"

    def check_node_image_age(self, max_age_days=HOBBY_NODE_IMAGE_MAX_AGE_DAYS):
        output = self.run_command_on_droplet(
            "for image in $(docker ps --format '{{.Image}}' | sort -u); do "
            'echo "$image $(docker image inspect --format \'{{.Created}}\' "$image" 2>/dev/null)"; done',
            timeout=120,
        )
        if not output:
            return False, "Could not read the image list from the droplet"

        now = datetime.datetime.now(datetime.UTC)
        ages: dict[str, int] = {}
        for line in output.strip().splitlines():
            fields = line.split()
            if len(fields) != 2:
                continue
            image, created = fields
            if image.rsplit(":", 1)[0].rsplit("/", 1)[-1] != HOBBY_NODE_IMAGE_NAME:
                continue
            # Docker prints nanoseconds, which datetime does not parse, so only the seconds are read.
            ages[image] = (now - datetime.datetime.fromisoformat(created[:19] + "+00:00")).days
            print(f"  {ages[image]:4d} days  {image}", flush=True)

        if not ages:
            return (
                False,
                f"No running container uses a {HOBBY_NODE_IMAGE_NAME} image, so the image list is not a real reading",
            )
        stale = [f"{image} ({age} days)" for image, age in ages.items() if age > max_age_days]
        if stale:
            return False, (
                f"The Node image of this install is more than {max_age_days} days old: {', '.join(stale)}. "
                "CI builds it from master many times a day, so a tag that old is no longer published. "
                "Publish the image to that registry again, or point docker-compose.hobby.yml at the registry that has it."
            )
        return True, f"The Node image is at most {max_age_days} days old"

    @staticmethod
    def find_existing_droplet_for_pr(token, pr_number):
        """Find an existing droplet for a PR by tag"""
        if not pr_number or pr_number == "unknown":
            return None

        try:
            manager = digitalocean.Manager(token=token)
            tag_name = f"pr:{pr_number}"

            # Get all droplets with this tag
            tagged_droplets = manager.get_all_droplets(tag_name=tag_name)

            if tagged_droplets:
                # Return the first one (should only be one per PR)
                return tagged_droplets[0]
            return None
        except Exception as e:
            print(f"Error finding existing droplet: {e}")
            return None

    def update_existing_deployment(self, new_sha):
        """Update an existing droplet deployment with new code"""
        if not self.droplet:
            raise ValueError("No droplet configured")

        print(f"🔄 Updating existing deployment to SHA: {new_sha}")

        # Update repo checkout so compose files and other configs are current
        print("📦 Updating repo checkout...")
        update_repo_cmd = f"cd /hobby/posthog && git fetch origin {new_sha} && git checkout {new_sha}"
        result = self.run_ssh_command(update_repo_cmd, timeout=120)
        if result["exit_code"] != 0:
            raise RuntimeError(f"Failed to update repo checkout: {result['stderr']}")
        print("✅ Repo checkout updated")

        # Update .env file with new image tag
        update_env_cmd = (
            f"cd /hobby && sed -i 's/^POSTHOG_APP_TAG=.*/POSTHOG_APP_TAG={new_sha}/' .env && grep POSTHOG_APP_TAG .env"
        )
        result = self.run_ssh_command(update_env_cmd, timeout=30)
        if result["exit_code"] != 0:
            raise RuntimeError(f"Failed to update .env: {result['stderr']}")
        print(f"✅ Updated POSTHOG_APP_TAG to {new_sha}")

        # Resolve node image tag: ci-nodejs-container.yml tags as pr-<number> for PRs
        pr_tag = f"pr-{self.pr_number}" if self.pr_number and self.pr_number != "unknown" else None
        candidate_tag = pr_tag or new_sha
        print(f"🔍 Checking if node image exists with tag: {candidate_tag}...")
        check_node_cmd = self._node_image_exists_command(candidate_tag)
        result = self.run_ssh_command(check_node_cmd, timeout=30)
        if result["exit_code"] == 0:
            node_tag = candidate_tag
            print(f"✅ Node image found, using tag: {candidate_tag}")
        else:
            node_tag = "latest"
            print(f"ℹ️ Node image not found for {candidate_tag}, falling back to tag: latest")

        # Update or add POSTHOG_NODE_TAG in .env
        update_node_tag_cmd = (
            f"cd /hobby && "
            f"if grep -q '^POSTHOG_NODE_TAG=' .env; then "
            f"  sed -i 's/^POSTHOG_NODE_TAG=.*/POSTHOG_NODE_TAG={node_tag}/' .env; "
            f"else "
            f"  echo 'POSTHOG_NODE_TAG={node_tag}' >> .env; "
            f"fi && grep POSTHOG_NODE_TAG .env"
        )
        result = self.run_ssh_command(update_node_tag_cmd, timeout=30)
        if result["exit_code"] != 0:
            raise RuntimeError(f"Failed to update POSTHOG_NODE_TAG: {result['stderr']}")
        print(f"✅ Updated POSTHOG_NODE_TAG to {node_tag}")

        # Render docker-compose.yml again from the checkout, the way bin/upgrade-hobby does. A reused
        # preview otherwise keeps the services and image paths of the commit it was installed from.
        print("📝 Rendering docker-compose.yml from the checkout...")
        render_compose_cmd = (
            "cd /hobby && cp posthog/docker-compose.hobby.yml docker-compose.yml.tmpl && "
            "(set -a && . ./.env && set +a && "
            "bash posthog/bin/helpers/render-hobby-compose.sh < docker-compose.yml.tmpl > docker-compose.yml.new) && "
            "mv docker-compose.yml.new docker-compose.yml"
        )
        result = self.run_ssh_command(render_compose_cmd, timeout=30)
        if result["exit_code"] != 0:
            raise RuntimeError(f"Failed to render docker-compose.yml: {result['stderr']}")
        print("✅ docker-compose.yml rendered")

        # Update the baked-in image tags in docker-compose.yml.
        # The hobby-installer substitutes $POSTHOG_APP_TAG and $POSTHOG_NODE_TAG literally
        # into docker-compose.yml at install time, so updating .env alone has no effect on
        # which image docker-compose pull/up uses.
        print("📝 Updating baked-in image tags in docker-compose.yml...")
        update_compose_cmd = (
            f"cd /hobby && "
            f"sed -i 's|posthog/posthog:[a-f0-9]\\{{40\\}}|posthog/posthog:{new_sha}|g' docker-compose.yml && "
            f"sed -i 's|\\(posthog-node}}\\{{0,1\\}}\\):[^[:space:]]*|\\1:{node_tag}|g' docker-compose.yml"
        )
        result = self.run_ssh_command(update_compose_cmd, timeout=30)
        if result["exit_code"] != 0:
            raise RuntimeError(f"Failed to update docker-compose.yml: {result['stderr']}")
        print("✅ Updated docker-compose.yml image tags")

        # Sync docker-compose.base.yml from repo checkout so proxy config stays current
        print("📝 Syncing docker-compose.base.yml from repo...")
        sync_base_cmd = "cp /hobby/posthog/docker-compose.base.yml /hobby/docker-compose.base.yml"
        result = self.run_ssh_command(sync_base_cmd, timeout=30)
        if result["exit_code"] != 0:
            print(f"⚠️ Failed to sync docker-compose.base.yml: {result['stderr']}")
        else:
            print("✅ docker-compose.base.yml synced")

        # Pull new images with retry logic
        print("🐋 Pulling new Docker images...")
        pull_cmd = 'cd /hobby && for attempt in 1 2 3; do echo "Pull attempt $attempt/3"; docker-compose pull && break || { echo "Pull failed, waiting 30s..."; sleep 30; }; done'
        result = self.run_ssh_command(pull_cmd, timeout=800)
        if result["exit_code"] != 0:
            raise RuntimeError(f"Failed to pull images after 3 attempts: {result['stderr']}")
        print("✅ Images pulled successfully")

        # Restart services with new images
        print("🔄 Restarting services...")
        result = self.run_ssh_command("cd /hobby && docker-compose up -d --remove-orphans", timeout=300)
        if result["exit_code"] != 0:
            raise RuntimeError(f"Failed to restart services: {result['stderr']}")
        print("✅ Services restarted")

        # Wait a moment for services to stabilize
        print("⏳ Waiting for services to stabilize...")
        self.run_ssh_command("sleep 10", timeout=15)

        print(f"✅ Deployment updated successfully")
        return True

    def get_droplet_kernel_logs(self):
        """Attempt to get kernel logs from droplet via API"""
        if not self.droplet or not self.token:
            return None
        try:
            # Try to get serial console output (requires the droplet to have it enabled)
            url = f"https://api.digitalocean.com/v2/droplets/{self.droplet.id}/console"
            headers = {"Authorization": f"Bearer {self.token}"}
            response = requests.get(url, headers=headers, timeout=10)
            if response.status_code == 200:
                data = response.json()
                return data.get("console_output")
        except Exception as e:
            print(f"Could not fetch kernel logs: {e}")
        return None

    def check_container_health(self):
        """Check if all containers are running and not in a restart loop.
        Returns: (all_healthy, unhealthy_containers, all_containers)
        """
        import json

        # Get container status with restart count using docker inspect
        output = self.run_command_on_droplet(
            'docker ps -q | xargs -r docker inspect --format \'{"Name":"{{.Name}}","State":"{{.State.Status}}","RestartCount":{{.RestartCount}},"StartedAt":"{{.State.StartedAt}}"}\' 2>/dev/null || echo "[]"',
            timeout=30,
        )

        print(f"  [debug] docker inspect output: {output[:500] if output else 'None'}...", flush=True)

        if not output or not output.strip() or output.strip() == "[]":
            print(f"  [debug] No container output - SSH may have failed", flush=True)
            return (False, [], [])

        try:
            containers = [json.loads(line) for line in output.strip().split("\n") if line and line != "[]"]
            if not containers:
                return (False, [], [])

            unhealthy = []
            for c in containers:
                container_name = c.get("Name", "unknown").lstrip("/")
                # Convert container name to docker-compose service name
                # e.g., 'hobby-cymbal-1' -> 'cymbal', 'hobby-property-defs-rs-1' -> 'property-defs-rs'
                import re

                match = re.match(r"^hobby-(.+)-\d+$", container_name)
                service_name = match.group(1) if match else container_name

                state = c.get("State", "")
                restart_count = c.get("RestartCount", 0)

                # Worker gets special handling - it may restart while waiting for migrations
                # Allow "restarting" state (between restart cycles) as long as under threshold
                if service_name == "worker":
                    max_restarts = 30
                    if state not in ("running", "restarting"):
                        unhealthy.append({"Service": service_name, "State": state, "RestartCount": restart_count})
                    elif restart_count >= max_restarts:
                        unhealthy.append(
                            {
                                "Service": service_name,
                                "State": f"restarted {restart_count}x",
                                "RestartCount": restart_count,
                            }
                        )
                # Other containers must be running and under restart threshold
                elif state != "running":
                    unhealthy.append({"Service": service_name, "State": state, "RestartCount": restart_count})
                elif restart_count >= 3:
                    unhealthy.append(
                        {
                            "Service": service_name,
                            "State": f"restarted {restart_count}x",
                            "RestartCount": restart_count,
                        }
                    )

            all_healthy = len(unhealthy) == 0 and len(containers) > 0

            return (all_healthy, unhealthy, containers)
        except Exception as e:
            print(f"  ⚠️  Could not parse container status: {e}", flush=True)
            return (False, [], [])

    def wait_for_cloud_init(
        self, timeout_minutes: int = 35, retry_interval: int = 15
    ) -> tuple[bool, dict, datetime.datetime | None]:
        """Poll until cloud-init finishes or the stack starts.

        Returns (success, failure_details, cloud_init_finished_at).
        """
        start_time = datetime.datetime.now()
        last_log_fetch = -30
        attempt = 0

        print(f"⏱️  Waiting up to {timeout_minutes}min for cloud-init", flush=True)

        while True:
            now = datetime.datetime.now()
            elapsed = (now - start_time).total_seconds()

            if now > start_time + datetime.timedelta(minutes=timeout_minutes):
                print(f"\n❌ Cloud-init timed out after {timeout_minutes} minutes", flush=True)
                return (
                    False,
                    {
                        "reason": "cloud_init_timeout",
                        "message": f"Cloud-init did not finish within {timeout_minutes} minutes",
                    },
                    None,
                )

            attempt += 1
            if attempt % 10 == 0:
                print(f"⏱️  Still waiting... (attempt {attempt}, elapsed {int(elapsed)}s)", flush=True)

            try:
                # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                r = requests.get(f"http://{self.droplet.ip_address}/_health", timeout=10)  # HTTP: avoid DNS/TLS in CI
                if r.status_code == 200:
                    print(f"  Health endpoint responding (HTTP 200)", flush=True)
                else:
                    print(f"  Instance not ready (HTTP {r.status_code})", flush=True)
            except Exception as e:
                print(f"  Connection failed: {type(e).__name__}", flush=True)

            if int(elapsed) - last_log_fetch > 60:
                finished, success, status = self.check_cloud_init_status()
                if finished and not success:
                    print("\n❌ Cloud-init deployment FAILED", flush=True)
                    return (
                        False,
                        {
                            "reason": "cloud_init_failed",
                            "message": "Cloud-init deployment failed",
                            "status": status.get("status") if status else None,
                            "errors": status.get("errors") if status else None,
                        },
                        None,
                    )

                if finished and success:
                    finished_at = datetime.datetime.now()
                    print(f"\n📋 Cloud-init completed successfully ({int(elapsed)}s elapsed)", flush=True)
                    return (True, {}, finished_at)

                logs = self.fetch_cloud_init_logs()
                # FRAGILE: these strings come from bin/hobby-installer/core/install.go
                # (~line 192 step name, ~line 198 detail). Changing them there breaks this.
                if logs and "Start PostHog stack" in logs and "started" in logs:
                    finished_at = datetime.datetime.now()
                    print(
                        f"\n📋 Stack started, skipping cloud-init health wait ({int(elapsed)}s elapsed)",
                        flush=True,
                    )
                    return (True, {}, finished_at)

                print("\n📋 Cloud-init progress:", flush=True)
                if logs:
                    for line in logs.strip().split("\n")[-10:]:
                        print(f"  {line}", flush=True)

                last_log_fetch = int(elapsed)
                print()

            time.sleep(retry_interval)

    def wait_for_health_check(
        self,
        cloud_init_finished_at: datetime.datetime,
        timeout_minutes: int = 60,
        retry_interval: int = 15,
        stability_period: int = 300,
        startup_grace_seconds: int = 300,
    ) -> tuple[bool, dict]:
        """Poll /_health until PostHog is stable.

        Returns (success, failure_details).
        """

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        start_time = datetime.datetime.now()
        deadline = start_time + datetime.timedelta(minutes=timeout_minutes)
        attempt = 0
        last_error = None
        http_502_count = 0
        connection_error_count = 0
        last_log_fetch = -30
        containers_healthy_since: datetime.datetime | None = None

        print(f"⏱️  Waiting up to {timeout_minutes}min for health check", flush=True)

        while True:
            now = datetime.datetime.now()
            elapsed = (now - start_time).total_seconds()

            past_deadline = now > deadline
            in_stability_window = containers_healthy_since is not None
            if past_deadline and not in_stability_window:
                print(f"\nFailure - health check timed out after {timeout_minutes} minutes", flush=True)
                return (
                    False,
                    {
                        "reason": "health_timeout",
                        "message": f"Health check did not pass within {timeout_minutes} minutes",
                        "connection_errors": connection_error_count,
                        "http_502_count": http_502_count,
                        "last_error": last_error,
                    },
                )

            attempt += 1
            if attempt % 10 == 0:
                print(f"⏱️  Still trying... (attempt {attempt}, elapsed {int(elapsed)}s)", flush=True)
            print(f"Trying to connect... (attempt {attempt})", flush=True)

            health_check_passed = False
            all_healthy = False
            try:
                # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-with-http.request-with-http
                r = requests.get(f"http://{self.droplet.ip_address}/_health", timeout=10)  # HTTP: avoid DNS/TLS in CI
                if r.status_code == 200:
                    health_check_passed = True
                else:
                    if r.status_code == 502:
                        http_502_count += 1
                    print(f"Instance not ready (HTTP {r.status_code})", flush=True)
            except Exception as e:
                last_error = type(e).__name__
                connection_error_count += 1
                print(f"Connection failed: {type(e).__name__}", flush=True)

            if int(elapsed) - last_log_fetch > 60:
                print("\n🐳 Container status:", flush=True)
                _, stopped, containers = self.check_container_health()
                if containers:
                    running_count = len(containers) - len(stopped)
                    print(f"  Running: {running_count}/{len(containers)} containers", flush=True)

                if not health_check_passed:
                    self._print_container_logs()

                last_log_fetch = int(elapsed)
                print()

            all_healthy, stopped, containers = self.check_container_health()
            past_grace = (now - cloud_init_finished_at).total_seconds() > startup_grace_seconds
            if not all_healthy and stopped and past_grace:
                print(f"\n❌ Container health check failed - failing fast", flush=True)
                self._print_failing_container_diagnostics(stopped)
                unhealthy_list = [f"{c.get('Service')}: {c.get('State')}" for c in stopped]
                return (
                    False,
                    {
                        "reason": "container_unhealthy",
                        "message": "Container health check failed",
                        "unhealthy_containers": unhealthy_list,
                    },
                )

            if health_check_passed:
                if containers_healthy_since is None:
                    containers_healthy_since = datetime.datetime.now()
                    print(f"  ✅ All containers running, starting stability timer", flush=True)
                else:
                    stable_for = (datetime.datetime.now() - containers_healthy_since).total_seconds()
                    if stable_for >= stability_period:
                        total = (datetime.datetime.now() - cloud_init_finished_at).total_seconds()
                        print(
                            f"✅ Success - health check passed and containers stable for {int(stable_for)}s",
                            flush=True,
                        )
                        print(f"   Health check phase took: {int(total)}s", flush=True)
                        return (True, {})
                    else:
                        print(
                            f"  Health check passed, containers stable for {int(stable_for)}s / {stability_period}s",
                            flush=True,
                        )
            elif not all_healthy:
                containers_healthy_since = None

            time.sleep(retry_interval)

    def _print_container_logs(self) -> None:
        """Print recent logs from web, worker, and proxy containers."""
        for name, tail in [("web", 15), ("worker", 10), ("proxy", 5)]:
            print(f"\n📋 {name} container logs (last {tail} lines):", flush=True)
            result = self.run_ssh_command(f"docker logs --tail={tail} hobby-{name}-1 2>&1 || true", timeout=15)
            if result["exit_code"] == 0 and result["stdout"].strip():
                for line in result["stdout"].strip().split("\n"):
                    print(f"  [{name}] {line}", flush=True)

    def _print_failing_container_diagnostics(self, stopped_containers: list[dict]) -> None:
        """Print diagnostic info for failing containers."""
        failing_names = []
        for c in stopped_containers:
            container_info = f"{c.get('Service')}: {c.get('State')}"
            failing_names.append(c.get("Service", "unknown"))
            print(f"    ❌ {container_info}", flush=True)

        self.fetch_and_print_failing_container_logs(failing_names)

        print(f"\n📋 Checking kafka-init status:", flush=True)
        kafka_init_result = self.run_ssh_command(
            "docker ps -a --filter name=hobby-kafka-init --format '{{.Names}}: {{.Status}}'", timeout=15
        )
        if kafka_init_result["exit_code"] == 0 and kafka_init_result["stdout"]:
            print(f"    {kafka_init_result['stdout'].strip()}", flush=True)
        kafka_logs_result = self.run_ssh_command("docker logs hobby-kafka-init-1 2>&1 || true", timeout=15)
        if kafka_logs_result["exit_code"] == 0 and kafka_logs_result["stdout"]:
            for line in kafka_logs_result["stdout"].strip().split("\n")[-20:]:
                print(f"    {line}", flush=True)

        print(f"\n📋 Checking for OOM kills:", flush=True)
        oom_result = self.run_ssh_command("dmesg | grep -i 'oom\\|killed process' | tail -10 || true", timeout=15)
        if oom_result["exit_code"] == 0 and oom_result["stdout"].strip():
            for line in oom_result["stdout"].strip().split("\n"):
                print(f"    {line}", flush=True)
        else:
            print(f"    No OOM kills found", flush=True)

        print(f"\n📋 Memory usage:", flush=True)
        mem_result = self.run_ssh_command("free -h", timeout=15)
        if mem_result["exit_code"] == 0 and mem_result["stdout"]:
            for line in mem_result["stdout"].strip().split("\n"):
                print(f"    {line}", flush=True)

        print(f"\n📍 For debugging, SSH to: ssh root@{self.droplet.ip_address}", flush=True)

    def test_deployment_with_details(
        self,
        cloud_init_timeout=35,
        health_timeout=60,
        retry_interval=15,
        stability_period=300,
        startup_grace_seconds=300,
    ) -> tuple[bool, dict]:
        """Wait for cloud-init then health check, with separate timeouts for each phase."""
        if not self.hostname:
            return (False, {"reason": "no_hostname", "message": "No hostname configured"})

        print(
            f"⏱️  Timeouts: cloud-init {cloud_init_timeout}min, health check {health_timeout}min after cloud-init",
            flush=True,
        )

        cloud_init_ok, details, finished_at = self.wait_for_cloud_init(cloud_init_timeout, retry_interval)
        if not cloud_init_ok:
            return (False, details)

        health_ok, details = self.wait_for_health_check(
            finished_at, health_timeout, retry_interval, stability_period, startup_grace_seconds
        )
        return (health_ok, details)

    def create_dns_entry(self, type, name, data, ttl=30):
        self.domain = digitalocean.Domain(token=self.token, name=DOMAIN)
        self.record = self.domain.create_new_domain_record(type=type, name=name, data=data, ttl=ttl)
        return self.record

    def create_dns_entry_for_instance(self):
        if not self.droplet:
            return
        self.record = self.create_dns_entry(type="A", name=self.name, data=self.get_public_ip())
        return self.record

    def destroy_self(self, retries=3):
        if not self.droplet or not self.domain or not self.record:
            return
        droplet_id = self.droplet.id
        record_id = self.record["domain_record"]["id"]
        self.destroy_environment(droplet_id=droplet_id, record_id=record_id, retries=retries)

    @staticmethod
    def destroy_environment(droplet_id, record_id, retries=3):
        """Destroy droplet and DNS record with retries."""
        token = os.getenv("DIGITALOCEAN_TOKEN")
        droplet = digitalocean.Droplet(token=token, id=droplet_id)
        domain = digitalocean.Domain(token=token, name=DOMAIN)

        def destroy_with_retry(name, destroy_fn):
            for attempt in range(1, retries + 2):
                try:
                    destroy_fn()
                    print(f"✅ {name} destroyed")
                    return True
                except digitalocean.NotFoundError:
                    print(f"✅ {name} not found (already cleaned up)")
                    return True
                except Exception as e:
                    print(f"⚠️  Attempt {attempt}/{retries + 1} - Could not destroy {name}: {type(e).__name__}")
                    if attempt <= retries:
                        time.sleep(2)
            print(f"❌ Failed to destroy {name} after {retries + 1} attempts")
            return False

        print("Destroying the droplet")
        droplet_destroyed = destroy_with_retry("Droplet", droplet.destroy)

        print("Destroying the DNS entry")
        dns_destroyed = destroy_with_retry("DNS record", lambda: domain.delete_domain_record(id=record_id))

        if not droplet_destroyed or not dns_destroyed:
            failed = []
            if not droplet_destroyed:
                failed.append(f"droplet {droplet_id}")
            if not dns_destroyed:
                failed.append(f"DNS record {record_id}")
            raise Exception(f"⚠️  Failed to destroy {' and '.join(failed)} - manual cleanup may be required")

        print("\n✅ Cleanup completed")

    @staticmethod
    def find_dns_record_for_ip(token, ip_address):
        """Find DNS A record matching the given IP address."""
        try:
            domain = digitalocean.Domain(token=token, name=DOMAIN)
            for record in domain.get_records():
                if record.type == "A" and record.data == ip_address:
                    return record.id
        except Exception as e:
            print(f"Could not find DNS record: {e}")
        return None

    def run_command_on_droplet(self, command, timeout=60):
        """Run a command on the droplet via SSH and return stdout, or None on failure."""
        if not self.droplet or not self.ssh_private_key:
            return None
        result = self.run_ssh_command(command, timeout=timeout)
        return result["stdout"] if result["exit_code"] == 0 else None

    def fetch_cloud_init_logs(self):
        """Fetch cloud-init logs via SSH."""
        return self.run_command_on_droplet("cat /var/log/cloud-init-output.log", timeout=30)

    def fetch_and_print_failing_container_logs(self, failing_containers, tail=100):
        """Fetch and print logs for failing containers, and save to files."""
        if not failing_containers:
            return

        for container in failing_containers:
            print(f"\n📋 Logs for {container}:", flush=True)

            # First, get container inspect info for exit code and OOM status
            inspect_cmd = f"docker inspect hobby-{container}-1 --format '{{{{.State.ExitCode}}}} {{{{.State.OOMKilled}}}} {{{{.State.Error}}}}' 2>&1 || true"
            inspect_result = self.run_ssh_command(inspect_cmd, timeout=15)
            if inspect_result["exit_code"] == 0 and inspect_result["stdout"].strip():
                print(f"    [container state] {inspect_result['stdout'].strip()}", flush=True)

            # Use docker logs directly - works better for restarting containers
            logs_cmd = f"docker logs --tail={tail} hobby-{container}-1 2>&1 || true"
            print(f"    [debug] Running: {logs_cmd}", flush=True)
            result = self.run_ssh_command(logs_cmd, timeout=30)
            print(
                f"    [debug] Exit code: {result['exit_code']}, stdout len: {len(result.get('stdout', ''))}", flush=True
            )
            container_logs = result["stdout"] if result["exit_code"] == 0 else None

            if container_logs:
                # Print last 50 lines to console
                log_lines = container_logs.strip().split("\n")[-50:]
                for log_line in log_lines:
                    print(f"    {log_line}", flush=True)

                # Save full logs to file for artifact upload
                safe_name = container.replace("/", "-").replace(" ", "_")
                log_path = f"/tmp/container-{safe_name}.log"
                try:
                    with open(log_path, "w") as f:
                        f.write(container_logs)
                    print(f"    (Full logs saved to {log_path})", flush=True)
                except Exception as e:
                    print(f"    ⚠️  Could not save logs: {e}", flush=True)

                # Search for errors in the full logs
                print(f"\n📋 Searching for errors in {container} logs:", flush=True)
                error_cmd = f"docker logs hobby-{container}-1 2>&1 | grep -i -E 'error|exception|traceback|failed|killed|signal|exited|docker-worker-celery' | tail -30 || true"
                error_result = self.run_ssh_command(error_cmd, timeout=30)
                if error_result["exit_code"] == 0 and error_result["stdout"].strip():
                    for line in error_result["stdout"].strip().split("\n"):
                        print(f"    ❌ {line}", flush=True)
                else:
                    print(f"    No obvious errors found", flush=True)

                # Check docker events for the container to see restart reasons
                print(f"\n📋 Docker events for {container} (last 5 mins):", flush=True)
                events_cmd = f"docker events --filter container=hobby-{container}-1 --since 5m --until 0s 2>&1 | head -20 || true"
                events_result = self.run_ssh_command(events_cmd, timeout=15)
                if events_result["exit_code"] == 0 and events_result["stdout"].strip():
                    for line in events_result["stdout"].strip().split("\n"):
                        print(f"    {line}", flush=True)
                else:
                    print(f"    No events captured", flush=True)

                # Check full container state including FinishedAt
                print(f"\n📋 Full container state for {container}:", flush=True)
                state_cmd = f"docker inspect hobby-{container}-1 --format '{{{{json .State}}}}' 2>&1 | python3 -m json.tool || true"
                state_result = self.run_ssh_command(state_cmd, timeout=15)
                if state_result["exit_code"] == 0 and state_result["stdout"].strip():
                    for line in state_result["stdout"].strip().split("\n")[:15]:
                        print(f"    {line}", flush=True)
            else:
                print(f"    (no logs available)", flush=True)

    def check_cloud_init_status(self):
        """Returns: (finished, success, status_dict)"""
        import json

        if not self.droplet or not self.ssh_private_key:
            return (False, False, None)

        try:
            result = self.run_ssh_command("cloud-init status --format=json", timeout=15)
            if result["exit_code"] != 0:
                return (False, False, None)

            status = json.loads(result["stdout"])
            finished = status.get("status") in ["done", "error"]
            success = status.get("status") == "done" and not status.get("errors")
            return (finished, success, status)
        except Exception:
            return (False, False, None)

    def export_droplet(self):
        if not self.droplet:
            print("Droplet not found. Exiting")
            exit(1)
        if not self.record:
            print("DNS record not found. Exiting")
            exit(1)
        record_id = self.record["domain_record"]["id"]
        record_name = self.record["domain_record"]["name"]
        droplet_id = self.droplet.id
        ip_address = self.droplet.ip_address

        print(f"Exporting the droplet ID: {self.droplet.id} and DNS record ID: {record_id} for name {self.name}")

        # Save to file for debugging on failure
        with open("/tmp/droplet_info.txt", "w") as f:
            f.write(f"Droplet ID: {droplet_id}\n")
            f.write(f"Droplet IP: {ip_address}\n")
            f.write(f"DNS Record ID: {record_id}\n")
            f.write(f"DNS Record Name: {record_name}\n")
            f.write(f"SSH: ssh root@{ip_address}\n")
            f.write(f"URL: https://{record_name}.posthog.cc\n")

        # Export to GitHub env
        env_file_name = os.getenv("GITHUB_ENV")
        with open(env_file_name, "a") as env_file:
            env_file.write(f"HOBBY_DROPLET_ID={droplet_id}\n")
            env_file.write(f"HOBBY_DROPLET_IP={ip_address}\n")
            env_file.write(f"HOBBY_DNS_RECORD_ID={record_id}\n")
            env_file.write(f"HOBBY_DNS_RECORD_NAME={record_name}\n")
            env_file.write(f"HOBBY_NAME={self.name}\n")
            env_file.write("HOBBY_DROPLET_NEW=true\n")

    def ensure_droplet(self, ssh_enabled=True):
        self.create_droplet(ssh_enabled=ssh_enabled)
        self.block_until_droplet_is_started()
        self.create_dns_entry_for_instance()
        self.export_droplet()


# Legacy standalone comment marker. New runs post into the shared CI report comment
# instead, and delete-legacy-comments.mjs cleans up any leftover standalone comment.
COMMENT_MARKER = "<!-- hobby-smoke-test -->"
CI_REPORT_MARKER = "<!-- posthog-ci-report -->"
CI_REPORT_SECTION_ID = "hobby-deploy"
CI_REPORT_SECTION_RE = re.compile(
    rf"<!-- ci-report:section:{CI_REPORT_SECTION_ID}:([A-Za-z0-9+/=]*) -->\n"
    rf"([\s\S]*?)\n<!-- ci-report:section-end:{CI_REPORT_SECTION_ID} -->"
)


@dataclass(frozen=True)
class PRCommentContext:
    pr_number: str
    gh_token: str
    run_id: str | None = None
    run_attempt: str | None = None

    @classmethod
    def from_env(cls) -> "PRCommentContext | None":
        pr_number = os.environ.get("PR_NUMBER")
        gh_token = os.environ.get("GH_TOKEN")
        if not pr_number or not gh_token:
            return None
        return cls(
            pr_number=pr_number,
            gh_token=gh_token,
            run_id=os.environ.get("RUN_ID"),
            run_attempt=os.environ.get("RUN_ATTEMPT"),
        )


def _previous_smoke_test_state(ctx: PRCommentContext) -> tuple[bool, int]:
    """Read the previous smoke test outcome for flap detection.

    Checks the shared CI report comment's section first, falling back to the legacy
    standalone comment while open PRs still carry one.
    """
    headers = {
        "Authorization": f"token {ctx.gh_token}",
        "Accept": "application/vnd.github.v3+json",
    }
    repo = "PostHog/posthog"
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{repo}/issues/{ctx.pr_number}/comments",
            headers=headers,
            timeout=10,
        )
        if resp.status_code != 200:
            return False, 0
        for comment in resp.json():
            body = comment.get("body", "")
            if body.startswith(CI_REPORT_MARKER):
                section = CI_REPORT_SECTION_RE.search(body)
                if not section:
                    continue
                try:
                    meta = json.loads(base64.b64decode(section.group(1)))
                except Exception:
                    meta = {}
                was_failure = meta.get("status") == "fail"
                count_match = re.search(r"Consecutive failures: (\d+)", section.group(2))
                if count_match:
                    return was_failure, int(count_match.group(1))
                return was_failure, 1 if was_failure else 0
            if COMMENT_MARKER in body:
                was_failure = "❌" in body
                count_match = re.search(r"Consecutive failures: (\d+)", body)
                if count_match:
                    return was_failure, int(count_match.group(1))
                return was_failure, 1 if was_failure else 0
    except Exception as e:
        print(f"⚠️  Could not fetch existing comments: {e}", flush=True)
    return False, 0


def _post_ci_report_section(status: str, summary: str, body: str) -> None:
    """Write our section of the shared CI report comment via the Node tooling that owns it."""
    try:
        subprocess.run(
            ["node", ".github/scripts/post-reminder-section.mjs", CI_REPORT_SECTION_ID, status, summary],
            env={**os.environ, "BODY": body},
            timeout=120,
            check=False,
        )
        subprocess.run(
            ["node", "frontend/bin/ci-report/delete-legacy-comments.mjs"],
            timeout=120,
            check=False,
        )
    except Exception as e:
        print(f"⚠️  Could not post CI report section: {e}", flush=True)


def update_smoke_test_comment(
    ctx: PRCommentContext,
    success: bool,
    failure_details: dict,
) -> None:
    """Post the smoke test outcome as a collapsible section in the shared CI report comment.

    Detects flapping if the previous run failed and this one passed.
    """
    previous_was_failure, previous_failure_count = _previous_smoke_test_state(ctx)
    repo = "PostHog/posthog"

    # Build run link
    run_link = ""
    if ctx.run_id:
        attempt_suffix = f"/attempts/{ctx.run_attempt}" if ctx.run_attempt and ctx.run_attempt != "1" else ""
        run_link = f"https://github.com/{repo}/actions/runs/{ctx.run_id}{attempt_suffix}"

    # Build section content
    failure_count = 0
    if success:
        if previous_was_failure:
            # Flapping: was failing, now passing
            status = "warn"
            summary = f"flapping: passed after {previous_failure_count} failure(s)"
            body_content = (
                f"Test passed after {previous_failure_count} consecutive failure(s). This may indicate flaky behavior.\n\n"
                "The hobby deployment smoke test is now passing, but was failing on previous runs."
            )
        else:
            status = "ok"
            summary = "passed"
            body_content = "Hobby deployment smoke test passed successfully."
    else:
        status = "fail"
        failure_count = previous_failure_count + 1
        reason = failure_details.get("reason", "unknown")
        message = failure_details.get("message", "Unknown failure")
        summary = message

        body_content = f"**Failing fast because:** {message}\n\n"

        if reason == "container_unhealthy":
            unhealthy = failure_details.get("unhealthy_containers", [])
            if unhealthy:
                body_content += "**Unhealthy containers:**\n"
                for container in unhealthy:
                    body_content += f"- `{container}`\n"
        elif reason == "cloud_init_failed":
            errors = failure_details.get("errors")
            if errors:
                body_content += f"**Errors:** {errors}\n"
        elif reason == "timeout":
            body_content += f"**Connection errors:** {failure_details.get('connection_errors', 0)}\n"
            body_content += f"**HTTP 502 count:** {failure_details.get('http_502_count', 0)}\n"
            if failure_details.get("last_error"):
                body_content += f"**Last error:** {failure_details.get('last_error')}\n"

    # Build footer
    footer_parts = [f"[Run {ctx.run_id}]({run_link})" if run_link else None]
    if failure_count > 0:
        footer_parts.append(f"Consecutive failures: {failure_count}")
    footer = " | ".join(p for p in footer_parts if p)

    section_body = f"{body_content}\n\n---\n<sub>{footer}</sub>"
    _post_ci_report_section(status=status, summary=summary, body=section_body)


def main():
    command = sys.argv[1]
    if command == "create":
        if len(sys.argv) < 6:
            print("Please provide: branch, run_id, sha, pr_number")
            exit(1)
        branch = sys.argv[2]
        run_id = sys.argv[3]
        sha = sys.argv[4]
        pr_number = sys.argv[5]

        # Check if preview mode is enabled
        preview_mode = os.environ.get("PREVIEW_MODE", "false").lower() == "true"

        if preview_mode and pr_number != "unknown":
            # Preview mode: try to reuse existing droplet
            print(f"🔄 Preview mode enabled - checking for existing droplet for PR #{pr_number}", flush=True)
            token = os.environ.get("DIGITALOCEAN_TOKEN")
            existing_droplet = HobbyTester.find_existing_droplet_for_pr(token, pr_number)

            if existing_droplet:
                print(f"✅ Found existing droplet: {existing_droplet.name} (ID: {existing_droplet.id})", flush=True)
                print(f"  IP: {existing_droplet.ip_address}", flush=True)
                print(f"  Updating to SHA: {sha[:7]}", flush=True)

                # Use SSH key from secrets for accessing existing droplet
                ssh_key = os.environ.get("DIGITALOCEAN_SSH_PRIVATE_KEY")
                if not ssh_key:
                    print("❌ DIGITALOCEAN_SSH_PRIVATE_KEY not set - cannot update existing droplet", flush=True)
                    exit(1)

                # Create HobbyTester instance with existing droplet and deploy key
                ht = HobbyTester(
                    branch=branch,
                    name=existing_droplet.name,
                    sha=sha,
                    pr_number=pr_number,
                    droplet_id=existing_droplet.id,
                    ssh_private_key=ssh_key,
                )
                ht.droplet = existing_droplet

                # Update deployment
                ht.update_existing_deployment(sha)

                # Export minimal info for test step
                env_file_name = os.getenv("GITHUB_ENV")
                if env_file_name:
                    with open(env_file_name, "a") as env_file:
                        env_file.write(f"HOBBY_DROPLET_ID={existing_droplet.id}\n")
                        env_file.write(f"HOBBY_DROPLET_IP={existing_droplet.ip_address}\n")
                        env_file.write(f"HOBBY_NAME={existing_droplet.name}\n")
                        env_file.write("HOBBY_DROPLET_NEW=false\n")

                # Write droplet info file for GitHub deployment URL
                with open("/tmp/droplet_info.txt", "w") as f:
                    f.write(f"Droplet ID: {existing_droplet.id}\n")
                    f.write(f"Droplet IP: {existing_droplet.ip_address}\n")
                    f.write(f"SSH: ssh root@{existing_droplet.ip_address}\n")
                    f.write(f"URL: https://{ht.hostname}\n")

                print(f"✅ Preview deployment updated successfully", flush=True)
                print(f"🌐 URL: https://{ht.hostname}", flush=True)
            else:
                print(f"ℹ️  No existing droplet found - creating new one", flush=True)
                # Use stable PR-based name for preview deployments
                name = f"do-ci-hobby-pr-{pr_number}"
                print(f"Creating preview droplet for PR #{pr_number}", flush=True)
                print(f"  Branch: {branch}", flush=True)
                print(f"  SHA: {sha[:7]}", flush=True)
                print(f"  Droplet name: {name}", flush=True)
                ht = HobbyTester(
                    branch=branch,
                    name=name,
                    sha=sha,
                    pr_number=pr_number,
                )
                ht.ensure_droplet(ssh_enabled=True)
                print(
                    "Preview instance has started. You will be able to access it here after PostHog boots (~15 minutes):",
                    flush=True,
                )
                print(f"🌐 URL: https://{ht.hostname}", flush=True)
        else:
            # Smoke test mode: always create new ephemeral droplet
            # First, check if there's an orphaned preview droplet from a removed label
            token = os.environ.get("DIGITALOCEAN_TOKEN")
            if pr_number != "unknown":
                orphaned_droplet = HobbyTester.find_existing_droplet_for_pr(token, pr_number)
                if orphaned_droplet:
                    print(f"🧹 Found orphaned preview droplet for PR #{pr_number} - cleaning up", flush=True)
                    print(f"   (label was likely removed)", flush=True)
                    try:
                        record_id = HobbyTester.find_dns_record_for_ip(token, orphaned_droplet.ip_address)
                        HobbyTester.destroy_environment(droplet_id=orphaned_droplet.id, record_id=record_id)
                        print(f"✅ Cleaned up orphaned droplet", flush=True)
                    except Exception as e:
                        print(f"⚠️  Could not cleanup orphaned droplet: {e}", flush=True)

            name = f"do-ci-hobby-{run_id}"
            print(f"🧪 Smoke test mode - creating ephemeral droplet", flush=True)
            print(f"  Branch: {branch}", flush=True)
            print(f"  SHA: {sha[:7]}", flush=True)
            print(f"  PR: #{pr_number if pr_number != 'unknown' else 'N/A'}", flush=True)
            print(f"  Droplet name: {name}", flush=True)
            ht = HobbyTester(
                branch=branch,
                name=name,
                sha=sha,
                pr_number=pr_number,
            )
            ht.ensure_droplet(ssh_enabled=True)
            print(
                "Instance has started. You will be able to access it here after PostHog boots (~15 minutes):",
                flush=True,
            )
            print(f"https://{ht.hostname}", flush=True)

    if command == "destroy":
        print("Destroying droplet on Digitalocean for testing Hobby Deployment")
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")
        domain_record_id = os.environ.get("HOBBY_DNS_RECORD_ID")
        print(f"Droplet ID: {droplet_id}")
        print(f"Record ID: {domain_record_id}")
        HobbyTester.destroy_environment(droplet_id=droplet_id, record_id=domain_record_id)

    if command == "fetch-logs":
        print("Fetching logs from droplet", flush=True)
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")

        ht = HobbyTester(droplet_id=droplet_id)

        # Fetch and save cloud-init logs
        print("Fetching cloud-init logs...", flush=True)
        logs = ht.fetch_cloud_init_logs()
        if logs:
            artifact_path = "/tmp/cloud-init-output.log"
            with open(artifact_path, "w") as f:
                f.write(logs)
            print(f"Logs saved to {artifact_path} ({len(logs)} bytes)", flush=True)
        else:
            print("Could not fetch cloud-init logs", flush=True)

        # Fetch all docker-compose logs in one go
        print("Fetching all docker-compose logs...", flush=True)
        try:
            result = ht.run_command_on_droplet(
                "cd /hobby && sudo -E docker-compose -f docker-compose.yml logs --tail=100 --no-color 2>&1 | head -5000",
                timeout=120,
            )
            if result:
                log_path = "/tmp/docker-compose-logs.txt"
                with open(log_path, "w") as f:
                    f.write(result)
                print(f"Docker logs saved to {log_path} ({len(result)} bytes)", flush=True)
        except Exception as e:
            print(f"Could not fetch docker logs: {e}", flush=True)

    if command == "test":
        name = os.environ.get("HOBBY_NAME")
        record_id = os.environ.get("HOBBY_DNS_RECORD_ID")
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")
        ssh_key = os.environ.get("DIGITALOCEAN_SSH_PRIVATE_KEY")

        print("Waiting for deployment to become healthy", flush=True)
        print(f"Record ID: {record_id}", flush=True)
        print(f"Droplet ID: {droplet_id}", flush=True)
        print(f"SSH key available: {bool(ssh_key)}", flush=True)

        if not ssh_key:
            print("⚠️  WARNING: No SSH key - cannot detect cloud-init failures early!", flush=True)

        ht = HobbyTester(
            name=name,
            record_id=record_id,
            droplet_id=droplet_id,
            ssh_private_key=ssh_key,
        )
        preview_mode = os.environ.get("PREVIEW_MODE", "false") == "true"
        stability = 300 if preview_mode else 60
        health_success, failure_details = ht.test_deployment_with_details(stability_period=stability)

        pr_ctx = PRCommentContext.from_env()
        if pr_ctx:
            update_smoke_test_comment(
                ctx=pr_ctx,
                success=health_success,
                failure_details=failure_details,
            )

        if health_success:
            print("We succeeded", flush=True)
            exit()
        else:
            print("We failed", flush=True)
            exit(1)

    if command == "wait-for-cloud-init":
        name = os.environ.get("HOBBY_NAME")
        record_id = os.environ.get("HOBBY_DNS_RECORD_ID")
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")
        ssh_key = os.environ.get("DIGITALOCEAN_SSH_PRIVATE_KEY")

        ht = HobbyTester(name=name, record_id=record_id, droplet_id=droplet_id, ssh_private_key=ssh_key)
        success, details, finished_at = ht.wait_for_cloud_init()

        github_env = os.environ.get("GITHUB_ENV")
        if github_env:
            with open(github_env, "a") as f:
                f.write(f"CLOUD_INIT_OK={'true' if success else 'false'}\n")
                if finished_at:
                    f.write(f"CLOUD_INIT_FINISHED_AT={finished_at.isoformat()}\n")

        pr_ctx = PRCommentContext.from_env()
        if pr_ctx and not success:
            update_smoke_test_comment(ctx=pr_ctx, success=False, failure_details=details)

        exit(0 if success else 1)

    if command == "wait-for-health":
        name = os.environ.get("HOBBY_NAME")
        record_id = os.environ.get("HOBBY_DNS_RECORD_ID")
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")
        ssh_key = os.environ.get("DIGITALOCEAN_SSH_PRIVATE_KEY")

        finished_at_str = os.environ.get("CLOUD_INIT_FINISHED_AT")
        if not finished_at_str:
            print("❌ CLOUD_INIT_FINISHED_AT not set", flush=True)
            exit(1)
        finished_at = datetime.datetime.fromisoformat(finished_at_str)

        ht = HobbyTester(name=name, record_id=record_id, droplet_id=droplet_id, ssh_private_key=ssh_key)
        preview_mode = os.environ.get("PREVIEW_MODE", "false") == "true"
        stability = 300 if preview_mode else 60
        success, details = ht.wait_for_health_check(finished_at, stability_period=stability)

        pr_ctx = PRCommentContext.from_env()
        if pr_ctx:
            update_smoke_test_comment(ctx=pr_ctx, success=success, failure_details=details)

        exit(0 if success else 1)

    if command == "generate-demo-data":
        print("Generating demo data on droplet", flush=True)
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")

        ht = HobbyTester(droplet_id=droplet_id)
        success = ht.generate_demo_data()
        exit(0 if success else 1)

    if command == "smoke-test-ingestion":
        print("Running event ingestion smoke test", flush=True)
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")

        ht = HobbyTester(droplet_id=droplet_id)
        success, message = ht.smoke_test_ingestion()
        print(f"{'✅' if success else '❌'} {message}", flush=True)
        exit(0 if success else 1)

    if command == "check-memory-budget":
        print("Checking container memory against the budget", flush=True)
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")

        ht = HobbyTester(droplet_id=droplet_id)
        success, message = ht.check_memory_budget()
        print(f"{'✅' if success else '❌'} {message}", flush=True)
        exit(0 if success else 1)

    if command == "check-node-image-age":
        print("Checking the age of the Node image", flush=True)
        droplet_id = os.environ.get("HOBBY_DROPLET_ID")

        ht = HobbyTester(droplet_id=droplet_id)
        success, message = ht.check_node_image_age()
        print(f"{'✅' if success else '❌'} {message}", flush=True)
        exit(0 if success else 1)

    if command == "cleanup-stale":
        print("Cleaning up stale hobby preview droplets", flush=True)
        max_inactive_days = int(os.environ.get("MAX_INACTIVE_DAYS", "7"))
        dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"
        gh_token = os.environ.get("GH_TOKEN", "")

        if dry_run:
            print("🔍 DRY RUN - no changes will be made", flush=True)

        if not gh_token:
            print("⚠️  GH_TOKEN not set - cannot check PR status, will only use droplet age")

        token = os.environ.get("DIGITALOCEAN_TOKEN")
        if not token:
            print("❌ DIGITALOCEAN_TOKEN not set")
            exit(1)

        manager = digitalocean.Manager(token=token)
        all_droplets = manager.get_all_droplets()
        now = datetime.datetime.now(datetime.UTC)
        cleaned = 0
        cleaned_prs: list[str] = []

        for droplet in all_droplets:
            # Find droplets with pr:* tags (hobby previews)
            pr_tag = None
            for tag in droplet.tags:
                if tag.startswith("pr:"):
                    pr_tag = tag
                    break

            if not pr_tag:
                continue

            pr_number = pr_tag.split(":")[1]
            droplet_created = datetime.datetime.fromisoformat(droplet.created_at.replace("Z", "+00:00"))
            droplet_age_days = (now - droplet_created).days

            print(f"\n📦 Droplet: {droplet.name} (ID: {droplet.id})")
            print(f"   PR: #{pr_number}, Droplet age: {droplet_age_days} days")

            should_destroy = False
            reason = ""

            # Check PR status and activity (requires GH_TOKEN)
            if gh_token:
                try:
                    headers = {"Authorization": f"token {gh_token}", "Accept": "application/vnd.github.v3+json"}
                    resp = requests.get(
                        f"https://api.github.com/repos/PostHog/posthog/pulls/{pr_number}",
                        headers=headers,
                        timeout=10,
                    )
                    if resp.status_code == 200:
                        pr_data = resp.json()
                        pr_state = pr_data.get("state")

                        if pr_state == "closed":
                            should_destroy = True
                            reason = "PR is closed"
                        else:
                            # PR is open - check if it still has hobby-preview label
                            labels = [label.get("name", "").lower() for label in pr_data.get("labels", [])]
                            has_preview_label = "hobby-preview" in labels

                            if not has_preview_label:
                                should_destroy = True
                                reason = "PR no longer has hobby-preview label"
                            else:
                                # PR is open with label - check last activity
                                updated_at = pr_data.get("updated_at")
                                if updated_at:
                                    last_activity = datetime.datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                                    inactive_days = (now - last_activity).days
                                    print(f"   Last PR activity: {inactive_days} days ago")

                                    if inactive_days >= max_inactive_days:
                                        should_destroy = True
                                        reason = f"PR inactive for {inactive_days} days"
                    elif resp.status_code == 404:
                        should_destroy = True
                        reason = "PR not found"
                except Exception as e:
                    print(f"   ⚠️  Could not check PR status: {e}")
            else:
                # Fallback: use droplet age if no GH_TOKEN
                if droplet_age_days >= max_inactive_days:
                    should_destroy = True
                    reason = f"droplet older than {max_inactive_days} days (no GH_TOKEN to check PR)"

            if should_destroy:
                print(f"   🗑️  Will destroy: {reason}")
                if not dry_run:
                    try:
                        record_id = HobbyTester.find_dns_record_for_ip(token, droplet.ip_address)
                        HobbyTester.destroy_environment(droplet_id=droplet.id, record_id=record_id)
                        cleaned += 1
                        cleaned_prs.append(pr_number)
                    except Exception as e:
                        print(f"   ❌ Failed to destroy: {e}")
            else:
                print(f"   ✅ Keeping (PR open and active)")

        print(f"\n{'Would clean' if dry_run else 'Cleaned'} {cleaned} droplet(s)")

        # Output cleaned PR numbers for GitHub deployment cleanup
        if cleaned_prs:
            print(f"Cleaned PRs: {','.join(cleaned_prs)}")
            # Write to file for workflow to pick up
            with open("/tmp/cleaned_prs.txt", "w") as f:
                f.write(",".join(cleaned_prs))

    if command == "destroy-pr":
        # Destroy droplet for a specific PR number
        pr_number = os.environ.get("PR_NUMBER")
        if not pr_number:
            print("❌ PR_NUMBER not set")
            exit(1)

        print(f"Destroying droplet for PR #{pr_number}", flush=True)

        token = os.environ.get("DIGITALOCEAN_TOKEN")
        if not token:
            print("❌ DIGITALOCEAN_TOKEN not set")
            exit(1)

        droplet = HobbyTester.find_existing_droplet_for_pr(token=token, pr_number=pr_number)
        if not droplet:
            print(f"No droplet found for PR #{pr_number}")
            exit(0)

        print(f"Found droplet: {droplet.name} (ID: {droplet.id})")

        try:
            record_id = HobbyTester.find_dns_record_for_ip(token, droplet.ip_address)
            HobbyTester.destroy_environment(droplet_id=droplet.id, record_id=record_id)
            print(f"✅ Destroyed droplet for PR #{pr_number}")
        except Exception as e:
            print(f"❌ Failed to destroy: {e}")
            exit(1)


if __name__ == "__main__":
    main()
