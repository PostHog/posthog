from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.security.spreadsheet_safety import sanitize_formula_injection


class TestSanitizeFormulaInjection(SimpleTestCase):
    @parameterized.expand(
        [
            ("=SUM(A1:A10)", "'=SUM(A1:A10)"),
            ("+SUM(A1:A10)", "'+SUM(A1:A10)"),
            ("-SUM(A1:A10)", "'-SUM(A1:A10)"),
            ("@SUM(A1:A10)", "'@SUM(A1:A10)"),
            ("\tSUM(A1:A10)", "'\tSUM(A1:A10)"),
            ("\rSUM(A1:A10)", "'\rSUM(A1:A10)"),
            ('=CMD("cmd /C calc")', '\'=CMD("cmd /C calc")'),
        ]
    )
    def test_prefixes_leading_trigger(self, value: str, expected: str) -> None:
        assert sanitize_formula_injection(value) == expected

    @parameterized.expand(
        [
            ("x;=1+1;y", "x;'=1+1;y"),
            ("x;+1", "x;'+1"),
            ("x;-1", "x;'-1"),
            ("x;@SUM(A1)", "x;'@SUM(A1)"),
            ("x\t=1+1", "x\t'=1+1"),
            ("a;=1;b\t+2", "a;'=1;b\t'+2"),
            ("a;;=1", "a;;'=1"),
            ("=1;=2", "'=1;'=2"),
            ("\t=1", "'\t'=1"),
        ]
    )
    def test_prefixes_trigger_after_separator(self, value: str, expected: str) -> None:
        assert sanitize_formula_injection(value) == expected

    @parameterized.expand(
        [
            ("hello",),
            ("normal text",),
            ("123",),
            ("",),
            ("a;b;c",),
            ("x; =1",),
            ("x,=1",),
            ("x=1;y=2",),
            ("a-b;c+d",),
            ("x;",),
            (42,),
            (-5,),
            (3.14,),
            (-2.5,),
            (None,),
            (True,),
            (False,),
        ]
    )
    def test_passes_through_safe_values(self, value: Any) -> None:
        assert sanitize_formula_injection(value) == value
