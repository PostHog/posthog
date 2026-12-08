import io
import json
import time
import zipfile
import textwrap
from pathlib import Path

import pytest
from posthog.test.base import BaseTest

from django.db import transaction

from posthog.test.waiting import wait_until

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


def _jump_clock_past_any_deadline_once(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + (3600 if ready.exists() else 0))


def _is_running(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


def _wait_until_stopped(pid: int) -> bool:
    try:
        wait_until(lambda: not _is_running(pid), timeout=5.0, message=f"process {pid} did not stop")
    except AssertionError:
        return False
    return True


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

    with pytest.raises(TranspilerError, match="input"):
        transpile("é" * 20, max_input_bytes=30)

    assert not marker.exists()


def test_transpile_runs_frontend_type_under_a_reduced_heap_and_returns_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    with pytest.raises(TranspilerResourceError, match="timed out"):
        transpile("export const slow = true;")

    assert not _is_running(int(pid_file.read_text(encoding="utf-8")))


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

    assert _wait_until_stopped(int(grandchild_pid_file.read_text(encoding="utf-8")))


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
        with pytest.raises(TranspilerResourceError, match="stdout output exceeds"):
            transpile("export const big = true;", max_output_bytes=8192)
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

    with pytest.raises(TranspilerResourceError, match="stderr output exceeds"):
        transpile("invalid {", max_output_bytes=8192)


class TestSyncFromPluginArchiveOnTranspilerResourceError(BaseTest):
    @pytest.fixture(autouse=True)
    def _fixtures(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch

    def _plugin_with_site_ts(self, source: str) -> Plugin:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zip_file:
            zip_file.writestr("plugin.json", json.dumps({"name": "Site app"}))
            zip_file.writestr("site.ts", source)
        return Plugin.objects.create(
            organization=self.organization,
            name="Site app",
            plugin_type=Plugin.PluginType.CUSTOM,
            archive=archive.getvalue(),
        )

    def test_keeps_the_last_compiled_site_ts_when_a_recompile_times_out(self) -> None:
        _use_fake_transpiler(
            self.tmp_path,
            self.monkeypatch,
            """
            const chunks = [];
            process.stdin.on('data', (chunk) => chunks.push(chunk));
            process.stdin.on('end', () => process.stdout.write('compiled:' + Buffer.concat(chunks).toString('utf8')));
            """,
        )
        plugin = self._plugin_with_site_ts("export function inject() {}")
        PluginSourceFile.objects.sync_from_plugin_archive(plugin)

        ready = self.tmp_path / "ready"
        _use_fake_transpiler(
            self.tmp_path,
            self.monkeypatch,
            _hanging_transpiler_body(ready, self.tmp_path / "child.pid"),
        )
        _jump_clock_past_any_deadline_once(ready, self.monkeypatch)
        with pytest.raises(TranspilerResourceError):
            with transaction.atomic():
                PluginSourceFile.objects.sync_from_plugin_archive(plugin)

        site_ts = PluginSourceFile.objects.get(plugin=plugin, filename="site.ts")
        assert site_ts.status == PluginSourceFile.Status.TRANSPILED
        assert site_ts.transpiled == "compiled:export function inject() {}"
        assert site_ts.error is None
