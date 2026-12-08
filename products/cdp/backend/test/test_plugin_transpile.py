import os
import textwrap
from pathlib import Path

import pytest

from products.cdp.backend.models.plugin import TRANSPILE_MAX_OLD_SPACE_MB, TranspilerError, transpile


def _write_fake_transpiler(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "common" / "plugin_transpiler" / "dist" / "index.js"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return tmp_path


def test_transpile_rejects_input_exceeding_byte_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "spawned"
    base_dir = _write_fake_transpiler(
        tmp_path,
        f"""
        const fs = require('fs');
        fs.writeFileSync({str(marker)!r}, '1');
        process.stdout.write('ok');
        """,
    )
    monkeypatch.setattr("posthog.settings.base_variables.BASE_DIR", str(base_dir))

    with pytest.raises(TranspilerError, match="input"):
        transpile("é" * 20, max_input_bytes=30)

    assert not marker.exists()


def test_transpile_passes_heap_limit_and_returns_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base_dir = _write_fake_transpiler(
        tmp_path,
        """
        const chunks = [];
        process.stdin.on('data', (chunk) => chunks.push(chunk));
        process.stdin.on('end', () => {
            process.stdout.write(JSON.stringify({
                execArgv: process.execArgv,
                argv: process.argv.slice(2),
                input: Buffer.concat(chunks).toString('utf8'),
            }));
        });
        """,
    )
    monkeypatch.setattr("posthog.settings.base_variables.BASE_DIR", str(base_dir))

    output = transpile("export const x = 1;", type="frontend")

    assert output is not None
    assert f"--max-old-space-size={TRANSPILE_MAX_OLD_SPACE_MB}" in output
    assert '"--type","frontend"' in output
    assert "export const x = 1;" in output


def test_transpile_kills_subprocess_on_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid_file = tmp_path / "child.pid"
    base_dir = _write_fake_transpiler(
        tmp_path,
        f"""
        const fs = require('fs');
        fs.writeFileSync({str(pid_file)!r}, String(process.pid));
        setInterval(() => {{}}, 1000);
        """,
    )
    monkeypatch.setattr("posthog.settings.base_variables.BASE_DIR", str(base_dir))

    with pytest.raises(TranspilerError, match="timed out"):
        transpile("export const slow = true;", timeout_seconds=0.3)

    child_pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_transpile_kills_subprocess_on_oversized_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid_file = tmp_path / "flood.pid"
    base_dir = _write_fake_transpiler(
        tmp_path,
        f"""
        const fs = require('fs');
        fs.writeFileSync({str(pid_file)!r}, String(process.pid));
        const chunk = 'a'.repeat(4096);
        const timer = setInterval(() => {{
            try {{
                process.stdout.write(chunk);
            }} catch {{
                clearInterval(timer);
            }}
        }}, 1);
        """,
    )
    monkeypatch.setattr("posthog.settings.base_variables.BASE_DIR", str(base_dir))

    with pytest.raises(TranspilerError, match="output"):
        transpile("export const big = true;", max_output_bytes=8192, timeout_seconds=5.0)

    child_pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_transpile_raises_transpiler_error_with_bounded_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base_dir = _write_fake_transpiler(
        tmp_path,
        """
        process.stderr.write('syntax error at line 1');
        process.exit(1);
        """,
    )
    monkeypatch.setattr("posthog.settings.base_variables.BASE_DIR", str(base_dir))

    with pytest.raises(TranspilerError, match="syntax error at line 1"):
        transpile("invalid {")
