import textwrap
from pathlib import Path

import pytest

from products.cdp.backend.models import plugin as plugin_model
from products.cdp.backend.models.plugin import TranspilerError, transpile


def _use_fake_transpiler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    script = tmp_path / "common/plugin_transpiler/dist/index.js"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(textwrap.dedent(body))
    monkeypatch.setattr("posthog.settings.base_variables.BASE_DIR", str(tmp_path))


def test_transpile_rejects_input_exceeding_byte_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "spawned"
    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        f"require('fs').writeFileSync({str(marker)!r}, '1');",
    )
    monkeypatch.setattr(plugin_model, "TRANSPILE_MAX_INPUT_BYTES", 8)

    with pytest.raises(TranspilerError, match="maximum size"):
        transpile("é" * 5)

    assert not marker.exists()


def test_transpile_passes_heap_limit_argv_and_stdin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_fake_transpiler(
        tmp_path,
        monkeypatch,
        """
        const chunks = [];
        process.stdin.on('data', (chunk) => chunks.push(chunk));
        process.stdin.on('end', () => {
            process.stdout.write(JSON.stringify({
                execArgv: process.execArgv,
                argv: process.argv.slice(2),
                stdin: Buffer.concat(chunks).toString('utf8'),
            }));
        });
        """,
    )

    output = transpile("export const x = 1;", type="frontend")

    assert output is not None
    assert f"--max-old-space-size={plugin_model.TRANSPILE_MAX_OLD_SPACE_MB}" in output
    assert '["--type","frontend"]' in output
    assert "export const x = 1;" in output


def test_transpile_times_out_and_kills_hanging_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_fake_transpiler(tmp_path, monkeypatch, "setInterval(() => {}, 1000);")
    monkeypatch.setattr(plugin_model, "TRANSPILE_TIMEOUT_SECONDS", 0.2)

    with pytest.raises(TranspilerError, match="timed out"):
        transpile("export const x = 1;")


def test_transpile_reports_signal_terminated_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_fake_transpiler(tmp_path, monkeypatch, "process.kill(process.pid, 'SIGABRT');")

    with pytest.raises(TranspilerError, match="out of memory or was killed"):
        transpile("export const x = 1;")
