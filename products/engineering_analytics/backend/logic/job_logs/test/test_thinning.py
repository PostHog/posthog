from io import StringIO
from types import SimpleNamespace
from typing import cast

import pytest

from _pytest._io import TerminalWriter
from _pytest.terminal import TerminalReporter
from parameterized import parameterized

from posthog.conftest import _JUnitTimingsPlugin

from products.engineering_analytics.backend.logic.job_logs.thinning import ThinningConfig, thin_log, thin_log_lines

_CAP = ThinningConfig().max_lines
_TAIL = ThinningConfig().tail_lines


class TestThinLog:
    def test_returns_small_log_unchanged(self):
        text = "\n".join(f"step {i}" for i in range(_CAP))
        assert thin_log(text) == text

    def test_keeps_exception_at_end_of_long_recovered_traceback(self) -> None:
        failure = "ValueError: example fixture is unavailable"
        report = pytest.TestReport(
            nodeid="test_example.py::test_retry",
            location=("test_example.py", 1, "test_retry"),
            keywords={},
            outcome="failed",
            longrepr="\n".join([f"fixture frame {i}" for i in range(100)] + [failure]),
            when="setup",
        )
        output = StringIO()
        writer = TerminalWriter(output)
        reporter = SimpleNamespace(stats={"rerun": [report]}, hasopt=lambda _: True, write_sep=writer.sep, _tw=writer)
        _JUnitTimingsPlugin().pytest_terminal_summary(cast(TerminalReporter, reporter))
        noise = "\n".join(f"job output {i}" for i in range(1000))

        thinned = thin_log(f"{noise}\n{output.getvalue()}\n{noise}")

        assert failure in thinned
        assert "RERUN test_example.py::test_retry (setup)" in thinned
        assert "job output 500" not in thinned

    @parameterized.expand(
        [
            ("failure", "FAILED tests/test_widget.py::test_render - ConnectionError: disconnected"),
            ("retry", "RERUN tests/test_widget.py::test_render (call)"),
            ("warning", "##[warning]GeoIP database not found, continuing without it"),
            ("summary", "test result: FAILED. 412 passed; 1 failed"),
            ("exit", "##[error]Process completed with exit code 1."),
        ]
    )
    def test_keeps_failure_region_warning_and_summary(self, _name: str, marker: str) -> None:
        noise = [f"downloading package {i}" for i in range(2000)]
        failure = [
            marker,
            "example_client.py:42: ConnectionError: disconnected",
        ]
        out = thin_log("\n".join(noise + failure + noise))

        content = [line for line in out.splitlines() if "lines omitted" not in line]
        assert len(content) <= _CAP
        assert "lines omitted" in out
        for line in failure:
            assert line in out
        assert "downloading package 500" not in out

    @parameterized.expand(
        [
            ("errortracking_migration", "Applying posthog.0879_migrate_error_tracking_models... OK"),
            ("zero_failed_summary", "0 failed, 4210 passed"),
            ("error_substring", "set error_code on the row"),
        ]
    )
    def test_substring_noise_is_not_a_marker(self, _name, noise_line):
        middle = [f"{noise_line} #{i}" for i in range(1500)]
        out = thin_log("\n".join([*middle, "##[error]Process completed with exit code 1."]))

        assert f"{noise_line} #700" not in out
        assert "##[error]Process completed with exit code 1." in out

    def test_caps_pathological_log_with_many_markers(self):
        out = thin_log("\n".join(["##[error]boom"] * 5000))

        content = [line for line in out.splitlines() if "lines omitted" not in line]
        assert len(content) <= _CAP

    @parameterized.expand(
        [
            ("under_cap", 200, 200, 30, 0),
            ("over_cap", _CAP + 150, _CAP - _TAIL, 30, 0),
            ("tail_shorter_than_its_budget", _CAP + 150, _CAP - _TAIL, 0, _TAIL - 2),
        ]
    )
    def test_keeps_pytest_failed_lines_and_tail_when_context_exceeds_cap(
        self, _name: str, failed_count: int, kept_count: int, output_lines: int, summary_lines: int
    ) -> None:
        lines: list[str] = []
        failed: list[tuple[str, int]] = []
        for n in range(failed_count):
            lines.extend(f"test {n} output {i}" for i in range(output_lines))
            lines.append(f"FAILED tests/x.py::test_{n} - AssertionError")
            failed.append((lines[-1], len(lines)))
        lines.extend(f"summary {i}" for i in range(summary_lines))
        lines.append("##[error]Process completed with exit code 1.")

        thinned = thin_log_lines("\n".join(lines))

        kept_failed = [(line.text, line.original_line_number) for line in thinned if line.text.startswith("FAILED ")]
        assert kept_failed == failed[-kept_count:]
        assert len([line for line in thinned if line.original_line_number is not None]) <= _CAP
        tail = [(text, number) for number, text in enumerate(lines, 1)][-(summary_lines + 1) :]
        assert [(line.text, line.original_line_number) for line in thinned[-len(tail) :]] == tail
        dropped_count = failed_count - kept_count
        assert any(f"{dropped_count} of the omitted lines are pytest FAILED" in line.text for line in thinned) == bool(
            dropped_count
        )

    def test_thin_log_lines_anchors_kept_lines_to_original_positions(self):
        noise = [f"downloading package {i}" for i in range(2000)]
        lines = thin_log_lines("\n".join([*noise, "##[error]Process completed with exit code 1."]))

        last = lines[-1]
        assert last.text == "##[error]Process completed with exit code 1."
        assert last.original_line_number == 2001  # 2000 noise lines (1..2000), then the failure at 2001
        assert any(line.original_line_number is None and "lines omitted" in line.text for line in lines)

    def test_thin_log_lines_numbers_every_line_when_under_cap(self):
        assert [(line.text, line.original_line_number) for line in thin_log_lines("a\nb\nc")] == [
            ("a", 1),
            ("b", 2),
            ("c", 3),
        ]
