import io
import os
import json
import time
import signal
import zipfile
import textwrap
from pathlib import Path

import pytest
from posthog.test.base import APIBaseTest

from posthog.models.remote_config import RemoteConfig
from posthog.test.waiting import wait_until

from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.cdp.backend.models.plugin import (
    Plugin,
    PluginSourceFile,
    TranspilerError,
    TranspilerResourceError,
    transpile,
)


def _use_fake_transpiler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    script = tmp_path / "common" / "plugin_transpiler" / "dist" / "index.js"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    monkeypatch.setattr("posthog.settings.base_variables.BASE_DIR", str(tmp_path))


def _hanging_transpiler_body(ready: Path, pid_file: Path) -> str:
    return f"""
        const fs = require('fs');
        fs.writeFileSync({str(pid_file)!r}, String(process.pid));
        fs.writeFileSync({str(ready)!r}, '1');
        process.stderr.write('.');
        setInterval(() => {{}}, 1000);
        """


def _echo_transpiler_body() -> str:
    return """
        const chunks = [];
        process.stdin.on('data', (chunk) => chunks.push(chunk));
        process.stdin.on('end', () => process.stdout.write('compiled:' + Buffer.concat(chunks).toString('utf8')));
        """


def _jump_clock_past_any_deadline_once(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + (3600 if ready.exists() else 0))


def _is_running(pid: int) -> bool:
    if Path("/proc").is_dir():
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return False
        return state != "Z"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_until_stopped(pid: int) -> bool:
    try:
        wait_until(lambda: not _is_running(pid), timeout=5.0, message=f"process {pid} did not stop")
    except AssertionError:
        return False
    return True


def _zip_archive(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zip_file:
        for name, content in files.items():
            zip_file.writestr(name, content)
    return buf.getvalue()


def test_transpile_rejects_input_exceeding_byte_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "spawned"
    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        f"""
        const fs = require('fs');
        fs.writeFileSync({str(marker)!r}, '1');
        process.stdout.write('ok');
        """,
    )

    with pytest.raises(TranspilerResourceError, match="input") as raised:
        transpile("é" * 20, max_input_bytes=30)

    assert raised.value.is_size_limit is True
    assert not marker.exists()


def test_transpile_runs_frontend_type_under_a_reduced_heap_and_compiles_valid_js(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from posthog.settings.base_variables import BASE_DIR

    real_bundle = Path(BASE_DIR) / "common" / "plugin_transpiler" / "dist" / "index.js"
    if real_bundle.is_file():
        compiled = transpile("export function Frontend() { return <div>ok</div>; }", type="frontend")
        assert compiled is not None
        assert "Frontend" in compiled

    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        """
        const v8 = require('v8');
        const chunks = [];
        process.stdin.on('data', (chunk) => chunks.push(chunk));
        process.stdin.on('end', () => {
            process.stdout.write(JSON.stringify({
                heapLimitBytes: v8.getHeapStatistics().heap_size_limit,
                argv: process.argv.slice(2),
                input: Buffer.concat(chunks).toString('utf8'),
            }));
        });
        """,
    )

    output = transpile("export const x = 1;", type="frontend")

    assert output is not None
    result = json.loads(output)
    assert result["heapLimitBytes"] < 512 * 1024 * 1024
    assert result["argv"][-2:] == ["--type", "frontend"]
    assert result["input"] == "export const x = 1;"


def test_transpile_kills_subprocess_when_the_deadline_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ready = tmp_path / "ready"
    pid_file = tmp_path / "child.pid"
    _use_fake_transpiler(tmp_path, monkeypatch, _hanging_transpiler_body(ready, pid_file))
    _jump_clock_past_any_deadline_once(ready, monkeypatch)

    with pytest.raises(TranspilerResourceError, match="timed out") as raised:
        transpile("export const slow = true;")

    assert raised.value.is_size_limit is False
    assert not _is_running(int(pid_file.read_text(encoding="utf-8")))


def test_transpile_classifies_v8_oom_as_resource_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        """
        process.stderr.write('FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory', () => {
            process.exit(134);
        });
        """,
    )

    with pytest.raises(TranspilerResourceError, match="heap out of memory") as raised:
        transpile("export const huge = true;")

    assert raised.value.is_size_limit is False


def test_transpile_kills_the_process_group_after_a_successful_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grandchild_pid_file = tmp_path / "grandchild.pid"
    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        f"""
        const fs = require('fs');
        const {{ spawn }} = require('child_process');
        const grandchild = spawn(process.execPath, ['-e', 'setInterval(() => {{}}, 1000)'], {{ stdio: 'ignore' }});
        grandchild.unref();
        fs.writeFileSync({str(grandchild_pid_file)!r}, String(grandchild.pid));
        process.stdout.write('compiled');
        """,
    )

    assert transpile("export const x = 1;") == "compiled"

    grandchild_pid = int(grandchild_pid_file.read_text(encoding="utf-8"))
    try:
        assert _wait_until_stopped(grandchild_pid)
    finally:
        if _is_running(grandchild_pid):
            try:
                os.kill(grandchild_pid, signal.SIGKILL)
            except OSError:
                pass


@pytest.mark.parametrize("extra_bytes", [0, 1])
def test_transpile_caps_stdout_at_exactly_the_output_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_bytes: int
) -> None:
    pid_file = tmp_path / "child.pid"
    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        f"""
        const fs = require('fs');
        fs.writeFileSync({str(pid_file)!r}, String(process.pid));
        process.stdout.write('a'.repeat(8192 + {extra_bytes}), () => {{
            if ({extra_bytes} > 0) {{
                setInterval(() => {{}}, 1000);
            }}
        }});
        """,
    )

    if extra_bytes:
        with pytest.raises(TranspilerResourceError, match="stdout output exceeds") as raised:
            transpile("export const big = true;", max_output_bytes=8192)
        assert raised.value.is_size_limit is True
    else:
        assert transpile("export const big = true;", max_output_bytes=8192) == "a" * 8192

    assert not _is_running(int(pid_file.read_text(encoding="utf-8")))


def test_transpile_reports_stderr_at_exactly_the_output_limit_as_a_source_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        """
        process.stderr.write('e'.repeat(8192), () => process.exit(1));
        """,
    )

    with pytest.raises(TranspilerError) as raised:
        transpile("invalid {", max_output_bytes=8192)

    assert not isinstance(raised.value, TranspilerResourceError)
    assert str(raised.value) == "e" * 8192


def test_transpile_rejects_stderr_one_byte_over_the_output_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        """
        process.stderr.write('e'.repeat(8193), () => process.exit(1));
        """,
    )

    with pytest.raises(TranspilerResourceError, match="stderr output exceeds") as raised:
        transpile("invalid {", max_output_bytes=8192)

    assert raised.value.is_size_limit is True


class TestPluginTranspilerResourceErrorHandling(APIBaseTest):
    @pytest.fixture(autouse=True)
    def _fixtures(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.organization.plugins_access_level = self.organization.PluginsAccessLevel.ROOT
        self.organization.save()

    def _create_custom_plugin(self, site_source: str) -> Plugin:
        _use_fake_transpiler(self.tmp_path, self.monkeypatch, _echo_transpiler_body())
        archive = _zip_archive({"plugin.json": json.dumps({"name": "Site app"}), "site.ts": site_source})
        plugin = Plugin.objects.create(
            organization=self.organization,
            name="Site app",
            url="https://github.com/PostHog/example-site-app",
            plugin_type=Plugin.PluginType.CUSTOM,
            archive=archive,
        )
        PluginSourceFile.objects.sync_from_plugin_archive(plugin)
        return plugin

    def _stub_archive_download(self, target_module: str, files: dict[str, str]) -> None:
        archive = _zip_archive(files)
        plugin_json = json.loads(files["plugin.json"])

        def _fake_update(data: dict, _url: str) -> dict:
            data["archive"] = archive
            data["name"] = plugin_json["name"]
            return plugin_json

        self.monkeypatch.setattr(target_module, _fake_update)

    def test_upgrade_returns_503_and_preserves_prior_site_ts_on_timeout(self) -> None:
        plugin = self._create_custom_plugin("export function inject() { return 'v1'; }")
        self._stub_archive_download(
            "products.cdp.backend.api.plugin.update_validated_data_from_url",
            {
                "plugin.json": json.dumps({"name": "Site app v2"}),
                "site.ts": "export function inject() { return 'v2'; }",
            },
        )
        ready = self.tmp_path / "ready"
        _use_fake_transpiler(
            self.tmp_path,
            self.monkeypatch,
            _hanging_transpiler_body(ready, self.tmp_path / "child.pid"),
        )
        _jump_clock_past_any_deadline_once(ready, self.monkeypatch)

        response = self.client.post(f"/api/organizations/@current/plugins/{plugin.id}/upgrade")

        assert response.status_code == 503
        plugin.refresh_from_db()
        assert plugin.name == "Site app"
        site_ts = PluginSourceFile.objects.get(plugin=plugin, filename="site.ts")
        assert site_ts.status == PluginSourceFile.Status.TRANSPILED
        assert site_ts.source == "export function inject() { return 'v1'; }"
        assert site_ts.transpiled == "compiled:export function inject() { return 'v1'; }"

    def test_upgrade_returns_400_and_preserves_prior_site_ts_when_input_exceeds_limit(self) -> None:
        plugin = self._create_custom_plugin("export function inject() { return 'v1'; }")
        self.monkeypatch.setattr("products.cdp.backend.models.plugin.TRANSPILE_MAX_INPUT_BYTES", 64)
        self._stub_archive_download(
            "products.cdp.backend.api.plugin.update_validated_data_from_url",
            {
                "plugin.json": json.dumps({"name": "Site app oversized"}),
                "site.ts": "export const big = '" + ("x" * 200) + "';",
            },
        )

        response = self.client.post(f"/api/organizations/@current/plugins/{plugin.id}/upgrade")

        assert response.status_code == 400
        site_ts = PluginSourceFile.objects.get(plugin=plugin, filename="site.ts")
        assert site_ts.status == PluginSourceFile.Status.TRANSPILED
        assert site_ts.transpiled == "compiled:export function inject() { return 'v1'; }"

    def test_install_returns_400_and_rolls_back_plugin_row_when_output_exceeds_limit(self) -> None:
        self._stub_archive_download(
            "products.cdp.backend.models.plugin.update_validated_data_from_url",
            {
                "plugin.json": json.dumps({"name": "Oversized output app"}),
                "site.ts": "export const big = true;",
            },
        )
        _use_fake_transpiler(
            self.tmp_path,
            self.monkeypatch,
            "process.stdout.write('x'.repeat(2048));",
        )
        self.monkeypatch.setattr("products.cdp.backend.models.plugin.TRANSPILE_MAX_OUTPUT_BYTES", 512)

        response = self.client.post(
            "/api/organizations/@current/plugins/",
            {"plugin_type": Plugin.PluginType.CUSTOM, "url": "https://github.com/PostHog/oversized-app"},
        )

        assert response.status_code == 400
        assert not Plugin.objects.filter(url="https://github.com/PostHog/oversized-app").exists()

    def test_update_source_returns_503_without_saving_any_file_on_timeout(self) -> None:
        plugin = Plugin.objects.create(
            organization=self.organization,
            name="Source app",
            plugin_type=Plugin.PluginType.SOURCE,
        )
        PluginSourceFile.objects.create(
            plugin=plugin,
            filename="plugin.json",
            source=json.dumps({"name": "v1"}),
        )
        PluginSourceFile.objects.create(
            plugin=plugin,
            filename="site.ts",
            source="export function inject() { return 'v1'; }",
            transpiled="compiled:v1",
            status=PluginSourceFile.Status.TRANSPILED,
        )
        ready = self.tmp_path / "ready"
        _use_fake_transpiler(
            self.tmp_path,
            self.monkeypatch,
            _hanging_transpiler_body(ready, self.tmp_path / "child.pid"),
        )
        _jump_clock_past_any_deadline_once(ready, self.monkeypatch)

        response = self.client.patch(
            f"/api/organizations/@current/plugins/{plugin.id}/update_source",
            {
                "plugin.json": json.dumps({"name": "v2"}),
                "site.ts": "export function inject() { return 'v2'; }",
            },
            format="json",
        )

        assert response.status_code == 503
        plugin_json = PluginSourceFile.objects.get(plugin=plugin, filename="plugin.json")
        site_ts = PluginSourceFile.objects.get(plugin=plugin, filename="site.ts")
        assert plugin_json.source == json.dumps({"name": "v1"})
        assert site_ts.status == PluginSourceFile.Status.TRANSPILED
        assert site_ts.transpiled == "compiled:v1"

    def test_remote_config_omits_failing_site_function_without_blocking_other_updates(self) -> None:
        failing_fn = HogFunction.objects.create(
            team=self.team,
            name="Failing app",
            type="site_app",
            enabled=True,
            hog="export function onLoad() { return 'slow'; }",
        )
        healthy_fn = HogFunction.objects.create(
            team=self.team,
            name="Healthy app",
            type="site_app",
            enabled=True,
            hog="export function onLoad() { return 'fast'; }",
        )
        disabled_fn = HogFunction.objects.create(
            team=self.team,
            name="Disabled app",
            type="site_app",
            enabled=True,
            hog="export function onLoad() { return 'disable-me'; }",
        )
        _use_fake_transpiler(self.tmp_path, self.monkeypatch, _echo_transpiler_body())
        remote_config, _ = RemoteConfig.objects.get_or_create(team=self.team, defaults={"config": {}})
        remote_config.config = {"siteAppsJS": remote_config._build_site_apps_js()}
        remote_config.save(update_fields=["config"])

        disabled_fn.enabled = False
        disabled_fn.save(update_fields=["enabled"])

        _use_fake_transpiler(
            self.tmp_path,
            self.monkeypatch,
            """
            const chunks = [];
            process.stdin.on('data', (chunk) => chunks.push(chunk));
            process.stdin.on('end', () => {
                const body = Buffer.concat(chunks).toString('utf8');
                if (body.includes('slow')) {
                    process.exit(134);
                }
                process.stdout.write('compiled:' + body);
            });
            """,
        )

        rebuilt = remote_config._build_site_apps_js()
        joined = "\n".join(rebuilt)
        assert f"id: '{healthy_fn.id}'," in joined
        assert f"id: '{failing_fn.id}'," not in joined
        assert f"id: '{disabled_fn.id}'," not in joined
