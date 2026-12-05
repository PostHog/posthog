from django.test import SimpleTestCase

from parameterized import parameterized

from products.highlights.backend.facade.api import human, short


class TestFormatting(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "long text cuts at a word with no ellipsis",
                "Cannot read properties of undefined (reading 'earliest')",
                30,
                "Cannot read properties of",
            ),
            (
                "straight quotes become curly",
                "Cannot read properties of null (reading 'price') in user's cart",
                80,
                "Cannot read properties of null (reading ‘price’) in user’s cart",
            ),
        ]
    )
    def test_short(self, _name: str, text: str, limit: int, expected: str) -> None:
        self.assertEqual(short(text, limit), expected)

    @parameterized.expand([(842, "842"), (1240, "1.2k"), (9_960, "10k"), (999_960, "1.0M"), (2_350_000, "2.4M")])
    def test_human_never_prints_a_thousand_of_a_unit(self, value: float, expected: str) -> None:
        self.assertEqual(human(value), expected)
