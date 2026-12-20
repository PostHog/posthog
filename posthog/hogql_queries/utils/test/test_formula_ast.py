from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql.errors import ExposedHogQLError

from posthog.hogql_queries.utils.formula_ast import FormulaAST


class TestFormulaAST(SimpleTestCase):
    def _get_formula_ast(self) -> FormulaAST:
        formula = FormulaAST(data=[[1, 2, 3, 4], [1, 2, 3, 4]])
        return formula

    def test_addition(self):
        formula = self._get_formula_ast()
        response = formula.call("A+1")
        self.assertListEqual([2, 3, 4, 5], response)

    def test_subtraction(self):
        formula = self._get_formula_ast()
        response = formula.call("A-1")
        self.assertListEqual([0, 1, 2, 3], response)

    def test_multiplication(self):
        formula = self._get_formula_ast()
        response = formula.call("A*2")
        self.assertListEqual([2, 4, 6, 8], response)

    def test_division(self):
        formula = self._get_formula_ast()
        response = formula.call("A/2")
        self.assertListEqual([0.5, 1, 1.5, 2], response)

    def test_division_zero(self):
        formula = self._get_formula_ast()
        response = formula.call("A/0")
        self.assertListEqual([0, 0, 0, 0], response)

    def test_modulo(self):
        formula = self._get_formula_ast()
        response = formula.call("A%2")
        self.assertListEqual([1, 0, 1, 0], response)

    def test_power(self):
        formula = self._get_formula_ast()
        response = formula.call("A**2")
        self.assertListEqual([1, 4, 9, 16], response)

    def test_constants(self):
        formula = self._get_formula_ast()
        response = formula.call("1")
        self.assertListEqual([1, 1, 1, 1], response)

    def test_named_values(self):
        formula = self._get_formula_ast()
        response = formula.call("A+B")
        self.assertListEqual([2, 4, 6, 8], response)

    def test_named_values_lower_case(self):
        formula = self._get_formula_ast()
        response = formula.call("a+b")
        self.assertListEqual([2, 4, 6, 8], response)

    def test_unary_minus(self):
        formula = self._get_formula_ast()
        response = formula.call("-A")
        self.assertListEqual([-1, -2, -3, -4], response)

    def test_unary_plus(self):
        formula = self._get_formula_ast()
        response = formula.call("+A")
        self.assertListEqual([1, 2, 3, 4], response)

    @parameterized.expand(
        [
            ("leading_space", " A/B*100"),
            ("trailing_space", "A/B*100 "),
            ("both", "  A/B*100  "),
            ("leading_newline", "\nA/B*100"),
            ("tab", "\tA/B*100"),
        ]
    )
    def test_whitespace_padded_formula(self, _name: str, formula_str: str):
        # A stray leading space used to reach ast.parse and raise IndentationError,
        # failing the whole insight/dashboard query.
        formula = self._get_formula_ast()
        response = formula.call(formula_str)
        self.assertListEqual([100, 100, 100, 100], response)

    @parameterized.expand(
        [
            # Function-call syntax passes the frontend character filter but isn't computable,
            # so it must fail with a user-facing error rather than a raw TypeError (500).
            ("function_call", "AVG(A+B)"),
            ("nested_function_call", "A + SUM(B)"),
        ]
    )
    def test_unsupported_operations_raise_exposed_error(self, _name: str, expression: str):
        formula = self._get_formula_ast()
        with self.assertRaises(ExposedHogQLError):
            formula.call(expression)

    @parameterized.expand(
        [
            ("trailing_operator", "A+"),
            ("unclosed_parenthesis", "(A+B"),
            ("missing_operator", "A B"),
        ]
    )
    def test_malformed_formula_raises_exposed_error(self, _name: str, expression: str):
        formula = self._get_formula_ast()
        with self.assertRaises(ExposedHogQLError):
            formula.call(expression)
