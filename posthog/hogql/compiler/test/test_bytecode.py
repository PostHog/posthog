import pytest
from posthog.test.base import BaseTest

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql.compiler.bytecode import create_bytecode, execute_hog, to_bytecode
from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import QueryError, SyntaxError
from posthog.hogql.parser import parse_expr, parse_program

from common.hogvm.python.operation import (
    HOGQL_BYTECODE_IDENTIFIER as _H,
    HOGQL_BYTECODE_VERSION,
    Operation as op,
)


class TestBytecode(SimpleTestCase):
    def test_bytecode_create(self):
        self.assertEqual(to_bytecode("1 + 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.PLUS])
        self.assertEqual(to_bytecode("1 and 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 1, op.INTEGER, 2, op.AND, 2])
        self.assertEqual(to_bytecode("1 or 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 1, op.INTEGER, 2, op.OR, 2])
        self.assertEqual(
            to_bytecode("1 or (2 and 1) or 2"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.INTEGER,
                1,
                op.INTEGER,
                2,
                op.INTEGER,
                1,
                op.AND,
                2,
                op.INTEGER,
                2,
                op.OR,
                3,
            ],
        )
        self.assertEqual(
            to_bytecode("(1 or 2) and (1 or 2)"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.INTEGER,
                1,
                op.INTEGER,
                2,
                op.OR,
                2,
                op.INTEGER,
                1,
                op.INTEGER,
                2,
                op.OR,
                2,
                op.AND,
                2,
            ],
        )
        self.assertEqual(to_bytecode("not true"), [_H, HOGQL_BYTECODE_VERSION, op.TRUE, op.NOT])
        self.assertEqual(to_bytecode("true"), [_H, HOGQL_BYTECODE_VERSION, op.TRUE])
        self.assertEqual(to_bytecode("false"), [_H, HOGQL_BYTECODE_VERSION, op.FALSE])
        self.assertEqual(to_bytecode("null"), [_H, HOGQL_BYTECODE_VERSION, op.NULL])
        self.assertEqual(to_bytecode("3.14"), [_H, HOGQL_BYTECODE_VERSION, op.FLOAT, 3.14])
        self.assertEqual(
            to_bytecode("properties.bla"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "bla", op.STRING, "properties", op.GET_GLOBAL, 2],
        )
        self.assertEqual(
            to_bytecode("concat('arg', 'another')"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "arg", op.STRING, "another", op.CALL_GLOBAL, "concat", 2],
        )
        self.assertEqual(
            to_bytecode("ifNull(properties.email, false)"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.STRING,
                "email",
                op.STRING,
                "properties",
                op.GET_GLOBAL,
                2,
                op.JUMP_IF_STACK_NOT_NULL,
                2,
                op.POP,
                op.FALSE,
            ],
        )
        self.assertEqual(to_bytecode("1 = 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.EQ])
        self.assertEqual(to_bytecode("1 == 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.EQ])
        self.assertEqual(to_bytecode("1 != 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.NOT_EQ])
        self.assertEqual(to_bytecode("1 < 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.LT])
        self.assertEqual(to_bytecode("1 <= 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.LT_EQ])
        self.assertEqual(to_bytecode("1 > 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.GT])
        self.assertEqual(to_bytecode("1 >= 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.GT_EQ])
        self.assertEqual(to_bytecode("1 like 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.LIKE])
        self.assertEqual(to_bytecode("1 ilike 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.ILIKE])
        self.assertEqual(
            to_bytecode("1 not like 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.NOT_LIKE]
        )
        self.assertEqual(
            to_bytecode("1 not ilike 2"),
            [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.NOT_ILIKE],
        )
        self.assertEqual(to_bytecode("1 in 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.IN])
        self.assertEqual(
            to_bytecode("1 not in 2"), [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 2, op.INTEGER, 1, op.NOT_IN]
        )
        self.assertEqual(
            to_bytecode("'string' ~ 'regex'"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "regex", op.STRING, "string", op.REGEX],
        )
        self.assertEqual(
            to_bytecode("'string' =~ 'regex'"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "regex", op.STRING, "string", op.REGEX],
        )
        self.assertEqual(
            to_bytecode("'string' !~ 'regex'"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "regex", op.STRING, "string", op.NOT_REGEX],
        )
        self.assertEqual(
            to_bytecode("'string' ~* 'regex'"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "regex", op.STRING, "string", op.IREGEX],
        )
        self.assertEqual(
            to_bytecode("'string' =~* 'regex'"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "regex", op.STRING, "string", op.IREGEX],
        )
        self.assertEqual(
            to_bytecode("'string' !~* 'regex'"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "regex", op.STRING, "string", op.NOT_IREGEX],
        )
        self.assertEqual(
            to_bytecode("match('test', 'e.*')"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "test", op.STRING, "e.*", op.CALL_GLOBAL, "match", 2],
        )
        self.assertEqual(
            to_bytecode("match('test', '^e.*')"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "test", op.STRING, "^e.*", op.CALL_GLOBAL, "match", 2],
        )
        self.assertEqual(
            to_bytecode("match('test', 'x.*')"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "test", op.STRING, "x.*", op.CALL_GLOBAL, "match", 2],
        )
        self.assertEqual(
            to_bytecode("1 between 1 and 10"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.NULL,
                op.INTEGER,
                1,
                op.INTEGER,
                1,
                op.INTEGER,
                10,
                op.GET_LOCAL,
                2,
                op.NULL,
                op.NOT_EQ,
                op.GET_LOCAL,
                3,
                op.NULL,
                op.NOT_EQ,
                op.GET_LOCAL,
                1,
                op.NULL,
                op.NOT_EQ,
                op.AND,
                3,
                op.JUMP_IF_FALSE,
                14,
                op.GET_LOCAL,
                2,
                op.GET_LOCAL,
                1,
                op.GT_EQ,
                op.GET_LOCAL,
                3,
                op.GET_LOCAL,
                1,
                op.LT_EQ,
                op.AND,
                2,
                op.JUMP,
                1,
                op.FALSE,
                op.SET_LOCAL,
                0,
                op.POP,
                op.POP,
                op.POP,
            ],
        )
        self.assertEqual(
            to_bytecode("1 not between 1 and 10"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.NULL,
                op.INTEGER,
                1,
                op.INTEGER,
                1,
                op.INTEGER,
                10,
                op.GET_LOCAL,
                2,
                op.NULL,
                op.NOT_EQ,
                op.GET_LOCAL,
                3,
                op.NULL,
                op.NOT_EQ,
                op.GET_LOCAL,
                1,
                op.NULL,
                op.NOT_EQ,
                op.AND,
                3,
                op.JUMP_IF_FALSE,
                14,
                op.GET_LOCAL,
                2,
                op.GET_LOCAL,
                1,
                op.LT,
                op.GET_LOCAL,
                3,
                op.GET_LOCAL,
                1,
                op.GT,
                op.OR,
                2,
                op.JUMP,
                1,
                op.FALSE,
                op.SET_LOCAL,
                0,
                op.POP,
                op.POP,
                op.POP,
            ],
        )
        self.assertEqual(to_bytecode("not('test')"), [_H, HOGQL_BYTECODE_VERSION, op.STRING, "test", op.NOT])
        self.assertEqual(to_bytecode("not 'test'"), [_H, HOGQL_BYTECODE_VERSION, op.STRING, "test", op.NOT])
        self.assertEqual(
            to_bytecode("or('test', 'test2')"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "test", op.STRING, "test2", op.OR, 2],
        )
        self.assertEqual(
            to_bytecode("and('test', 'test2')"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "test", op.STRING, "test2", op.AND, 2],
        )

    @pytest.mark.skip(reason="C++ parsing is not working for these cases yet.")
    def test_bytecode_objects(self):
        self.assertEqual(
            to_bytecode("[1, 2, 3]"),
            [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 1, op.INTEGER, 2, op.INTEGER, 3, op.ARRAY, 3],
        )
        self.assertEqual(
            to_bytecode("[1, 2, 3][1]"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.INTEGER,
                1,
                op.INTEGER,
                2,
                op.INTEGER,
                3,
                op.ARRAY,
                3,
                op.INTEGER,
                1,
                op.GET_PROPERTY,
                1,
            ],
        )
        self.assertEqual(
            to_bytecode("{'a': 'b'}"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "a", op.STRING, "b", op.DICT, 1],
        )
        self.assertEqual(
            to_bytecode("{'a': 'b', 'c': 'd'}"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "a", op.STRING, "b", op.STRING, "c", op.STRING, "d", op.DICT, 2],
        )
        self.assertEqual(
            to_bytecode("{'a': 'b', 'c': {'a': 'b'}}"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.STRING,
                "a",
                op.STRING,
                "b",
                op.STRING,
                "c",
                op.STRING,
                "a",
                op.STRING,
                "b",
                op.DICT,
                1,
                op.DICT,
                2,
            ],
        )
        self.assertEqual(
            to_bytecode("['a', 'b']"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "a", op.STRING, "b", op.ARRAY, 2],
        )
        self.assertEqual(
            to_bytecode("('a', 'b')"),
            [_H, HOGQL_BYTECODE_VERSION, op.STRING, "a", op.STRING, "b", op.TUPLE, 2],
        )

    def test_bytecode_sql(self):
        self.assertEqual(
            to_bytecode("sql(1 + 1)"),
            [
                _H,
                1,
                op.STRING,
                "__hx_ast",
                op.STRING,
                "ArithmeticOperation",
                op.STRING,
                "left",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "Constant",
                op.STRING,
                "value",
                op.INTEGER,
                1,
                op.DICT,
                2,
                op.STRING,
                "right",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "Constant",
                op.STRING,
                "value",
                op.INTEGER,
                1,
                op.DICT,
                2,
                op.STRING,
                "op",
                op.STRING,
                "+",
                op.DICT,
                4,
            ],
        )

    def test_bytecode_sql_select(self):
        self.assertEqual(
            to_bytecode("(select 1)"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.STRING,
                "__hx_ast",
                op.STRING,
                "SelectQuery",
                op.STRING,
                "select",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "Constant",
                op.STRING,
                "value",
                op.INTEGER,
                1,
                op.DICT,
                2,
                op.ARRAY,
                1,
                op.DICT,
                2,
            ],
        )

        self.assertEqual(
            to_bytecode("(select b.* from b join a on a.id = b.id)"),
            [
                _H,
                HOGQL_BYTECODE_VERSION,
                op.STRING,
                "__hx_ast",
                op.STRING,
                "SelectQuery",
                op.STRING,
                "select",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "Field",
                op.STRING,
                "chain",
                op.STRING,
                "b",
                op.STRING,
                "*",
                op.ARRAY,
                2,
                op.STRING,
                "from_asterisk",
                op.INTEGER,
                False,
                op.DICT,
                3,
                op.ARRAY,
                1,
                op.STRING,
                "select_from",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "JoinExpr",
                op.STRING,
                "table",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "Field",
                op.STRING,
                "chain",
                op.STRING,
                "b",
                op.ARRAY,
                1,
                op.STRING,
                "from_asterisk",
                op.INTEGER,
                False,
                op.DICT,
                3,
                op.STRING,
                "next_join",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "JoinExpr",
                op.STRING,
                "join_type",
                op.STRING,
                "JOIN",
                op.STRING,
                "table",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "Field",
                op.STRING,
                "chain",
                op.STRING,
                "a",
                op.ARRAY,
                1,
                op.STRING,
                "from_asterisk",
                op.INTEGER,
                False,
                op.DICT,
                3,
                op.STRING,
                "constraint",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "JoinConstraint",
                op.STRING,
                "expr",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "CompareOperation",
                op.STRING,
                "left",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "Field",
                op.STRING,
                "chain",
                op.STRING,
                "a",
                op.STRING,
                "id",
                op.ARRAY,
                2,
                op.STRING,
                "from_asterisk",
                op.INTEGER,
                False,
                op.DICT,
                3,
                op.STRING,
                "right",
                op.STRING,
                "__hx_ast",
                op.STRING,
                "Field",
                op.STRING,
                "chain",
                op.STRING,
                "b",
                op.STRING,
                "id",
                op.ARRAY,
                2,
                op.STRING,
                "from_asterisk",
                op.INTEGER,
                False,
                op.DICT,
                3,
                op.STRING,
                "op",
                op.STRING,
                "==",
                op.DICT,
                4,
                op.STRING,
                "constraint_type",
                op.STRING,
                "ON",
                op.DICT,
                3,
                op.DICT,
                4,
                op.DICT,
                3,
                op.DICT,
                3,
            ],
        )

    def test_cohort_condition_rejects_boolean_id_that_equals_an_allowed_id(self):
        with self.assertRaises(QueryError) as e:
            create_bytecode(
                parse_expr("person.id in cohort true"), cohort_membership_supported=True, allowed_cohort_ids={1}
            )
        assert "Cohort conditions require a constant cohort id." in str(e.exception)

    def test_bytecode_create_query_error(self):
        with self.assertRaises(QueryError) as e:
            to_bytecode("1 in cohort 2")
        assert "Can't use cohorts in real-time filters." in str(e.exception)

        with self.assertRaises(QueryError) as e:
            execute_hog("globalVar := 1;")
        self.assertEqual(
            str(e.exception), 'Variable "globalVar" not declared in this scope. Can not assign to globals.'
        )

        with self.assertRaises(QueryError) as e:
            execute_hog("globalVar.properties.bla := 1;")
        self.assertEqual(
            str(e.exception), 'Variable "globalVar" not declared in this scope. Can not assign to globals.'
        )

    @parameterized.expand(
        [
            ("past the top of the stack", "let output := lower(output)\nreturn output"),
            ("within the stack", "let output := concat('PREFIX:', output)\nreturn output"),
        ]
    )
    def test_bytecode_variable_cannot_reference_itself(self, _name: str, source: str):
        with self.assertRaises(QueryError) as e:
            create_bytecode(parse_program(source))
        self.assertEqual(
            str(e.exception), "Variable `output` cannot be used inside its own declaration. Rename the new variable."
        )

    @parameterized.expand(
        [
            ("NOT (properties.x ILIKE '%a%')", "not(properties.x ILIKE '%a%')"),
            ("Not(properties.x)", "not(properties.x)"),
            ("COALESCE(properties.a, properties.b) = 'x'", "coalesce(properties.a, properties.b) = 'x'"),
            ("IF(properties.a, 1, 2)", "if(properties.a, 1, 2)"),
        ]
    )
    def test_bytecode_call_in_any_case_compiles_like_its_lowercase_spelling(self, typed: str, lowercase: str):
        context = HogQLContext(team_id=None)
        self.assertEqual(
            create_bytecode(parse_expr(typed), context=context).bytecode,
            create_bytecode(parse_expr(lowercase)).bytecode,
        )
        self.assertEqual(context.errors, [])

    @parameterized.expand(
        [
            ("TOSTRING",),
            ("TYPEOF",),
            ("MD5",),
        ]
    )
    def test_bytecode_call_in_any_case_without_a_library_function_is_not_implemented(self, name: str):
        context = HogQLContext(team_id=None)
        create_bytecode(parse_expr(f"{name}(properties.a)"), context=context)
        self.assertEqual([error.message for error in context.errors], [f"Hog function `{name}` is not implemented"])

    def test_bytecode_null_safe_comparison_calls_isNull(self):
        context = HogQLContext(team_id=None)
        bytecode = create_bytecode(parse_expr("properties.a > 1"), context=context, null_safe_comparisons=True).bytecode
        self.assertIn("isNull", bytecode)
        self.assertNotIn("isnull", bytecode)
        self.assertEqual(context.errors, [])

    def test_bytecode_in_repl(self):
        self.assertEqual(
            create_bytecode(parse_program("let a:=1"), in_repl=False).bytecode,
            [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 1, op.POP],
        )
        self.assertEqual(
            create_bytecode(parse_program("let a:=1"), in_repl=True).bytecode,
            [_H, HOGQL_BYTECODE_VERSION, op.INTEGER, 1],
        )


class TestBytecodeExecution(BaseTest):
    def test_bytecode_declared_function_wins_over_a_library_function_in_another_case(self):
        self.assertEqual(
            execute_hog("fun COALESCE(a, b) { return 'own' }\nreturn COALESCE(null, 'library')", team=self.team).result,
            "own",
        )

    def test_bytecode_lambda_can_reference_itself(self):
        # The guard above must not reach a lambda, whose body runs after the assignment completes.
        self.assertEqual(
            execute_hog("let f := (n) -> n <= 1 ? 1 : n * f(n - 1)\nreturn f(5)", team=self.team).result, 120
        )

    def test_bytecode_bare_throw(self):
        # A bare `throw` is rejected at parse time; `throw <expr>` still compiles.
        with self.assertRaises(SyntaxError):
            execute_hog("throw", team=self.team)
        create_bytecode(parse_program("throw Error('boom')"))

    def test_bytecode_execute(self):
        # Test a simple operations. The Hog execution itself is tested under common/hogvm/python/
        self.assertEqual(execute_hog("1 + 2", team=self.team).result, 3)
        self.assertEqual(
            execute_hog(
                """
            fun fibonacci(number) {
                if (number < 2) {
                    return number;
                } else {
                    return fibonacci(number - 1) + fibonacci(number - 2);
                }
            }
            return fibonacci(6);
        """,
                team=self.team,
            ).result,
            8,
        )

    def test_bytecode_hogqlx(self):
        self.assertEqual(
            execute_hog("<Sparkline data={[1,2,3]} />", team=self.team).result,
            {"__hx_tag": "Sparkline", "data": [1, 2, 3]},
        )
