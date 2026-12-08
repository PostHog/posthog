"""Replace SHA-1 digests that a query computes by hand with ClickHouse's native SHA1().

Queries that reproduce feature flag bucketing in HogQL need SHA-1. HogQL had no SHA-1 function for a long time, so
such queries build the 80-round compression out of arrayFold and bit functions. ClickHouse evaluates that per row
through generic array functions that copy their arguments on every step, so the digest costs far more than the rest
of the query.

The rewrite does not match a fixed query text. It finds each arrayFold whose initial accumulator is the SHA-1 initial
hash value (FIPS 180-4, section 5.3.1), follows the columns it reads through `SELECT *` subqueries, and picks the
string column that the digest is a function of. It then runs the expression in an interpreter that follows ClickHouse
semantics on a fixed set of messages, and rewrites only when every result equals hashlib's SHA-1 words. Anything the
interpreter cannot model exactly, such as an integer that would wrap or a function it does not know, leaves the query
unchanged.
"""

import math
import struct
import hashlib
import dataclasses
from collections.abc import Callable
from dataclasses import dataclass

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr
from posthog.hogql.visitor import TraversingVisitor, clear_locations

SHA1_INITIAL_HASH = (0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0)

# Lengths 55 to 57 and 119 to 121 sit on the padding boundaries, where the length field moves to a new block.
_TEST_MESSAGES: tuple[bytes, ...] = (
    b"",
    b"a",
    b"abc",
    b"x" * 55,
    b"x" * 56,
    b"x" * 57,
    b"y" * 63,
    b"y" * 64,
    b"y" * 65,
    b"z" * 119,
    b"z" * 120,
    b"z" * 121,
    "élodie@example.com".encode(),
    "用户-42".encode(),
    bytes(range(256)),
)


class _NotProvable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _IntType:
    signed: bool
    bits: int

    def fits(self, value: int) -> bool:
        if self.signed:
            return -(1 << (self.bits - 1)) <= value < (1 << (self.bits - 1))
        return 0 <= value < (1 << self.bits)


_INT64 = _IntType(signed=True, bits=64)
_UINT8 = _IntType(signed=False, bits=8)
_UINT64 = _IntType(signed=False, bits=64)
_INT32 = _IntType(signed=True, bits=32)


@dataclass(frozen=True, slots=True)
class _Int:
    value: int
    type: _IntType


Value = _Int | float | bytes | list


def _literal_type(value: int) -> _IntType:
    for bits in (8, 16, 32, 64):
        candidate = _IntType(signed=value < 0, bits=bits)
        if candidate.fits(value):
            return candidate
    raise _NotProvable("integer literal out of range")


def _next_size(bits: int) -> int:
    return min(bits * 2, 64)


def _checked(value: int, int_type: _IntType) -> _Int:
    # ClickHouse wraps integers that overflow their type. Refusing those values means that every value the
    # interpreter accepts is the value ClickHouse computes.
    if not int_type.fits(value):
        raise _NotProvable("integer would wrap")
    return _Int(value, int_type)


@dataclass(slots=True)
class _Scope:
    query: ast.SelectQuery
    aliases: dict[str, ast.Expr]
    child: "_Scope | None"


@dataclass(frozen=True, slots=True)
class _ColumnKey:
    scope_id: int
    name: str


class _ScopeCollector(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.scopes: dict[int, _Scope] = {}

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        super().visit_select_query(node)
        aliases: dict[str, ast.Expr] = {}
        for expr in node.select:
            _collect_aliases(expr, aliases)
        self.scopes[id(node)] = _Scope(query=node, aliases=aliases, child=None)
        table = node.select_from.table if node.select_from is not None else None
        passes_columns_through = (
            any(isinstance(expr, ast.Field) and expr.chain == ["*"] for expr in node.select)
            and isinstance(table, ast.SelectQuery)
            and node.select_from is not None
            and node.select_from.next_join is None
            and not table.group_by
            and not table.array_join_op
            and not table.window_exprs
            and not table.ctes
        )
        if passes_columns_through:
            assert isinstance(table, ast.SelectQuery)
            self.scopes[id(node)].child = self.scopes[id(table)]


def _collect_aliases(expr: ast.Expr, aliases: dict[str, ast.Expr]) -> None:
    if isinstance(expr, ast.Alias):
        aliases[expr.alias] = expr.expr
        _collect_aliases(expr.expr, aliases)
        return
    if isinstance(expr, ast.SelectQuery | ast.SelectSetQuery | ast.Lambda):
        return
    for child in _child_exprs(expr):
        _collect_aliases(child, aliases)


def _child_exprs(node: ast.AST) -> list[ast.Expr]:
    children: list[ast.Expr] = []
    for field in dataclasses.fields(node):
        if field.name == "type":
            continue
        value = getattr(node, field.name)
        if isinstance(value, ast.Expr):
            children.append(value)
        elif isinstance(value, list):
            children.extend(item for item in value if isinstance(item, ast.Expr))
    return children


@dataclass(frozen=True, slots=True)
class _Definition:
    key: _ColumnKey
    expr: ast.Expr
    scope: _Scope


def _resolve(name: str, scope: _Scope) -> _Definition | _ColumnKey:
    """Find the expression that defines `name` inside `scope`, the way HogQL looks up an unqualified field."""
    if name in scope.aliases:
        # An alias that also names a column of the subquery would make `SELECT *` export two columns of that name.
        if scope.child is not None and isinstance(_resolve(name, scope.child), _Definition):
            raise _NotProvable("alias shadows a subquery column")
        return _Definition(_ColumnKey(id(scope.query), name), scope.aliases[name], scope)
    if scope.child is not None:
        return _resolve(name, scope.child)
    return _ColumnKey(id(scope.query), name)


def _free_names(expr: ast.Expr, bound: frozenset[str] = frozenset()) -> set[str]:
    """Return the unqualified column names that `expr` reads.

    Qualified fields and subqueries add no names. The interpreter refuses them if the digest depends on them, and the
    source subquery of a digest usually reads joined tables through qualified fields that the digest never needs.
    """
    if isinstance(expr, ast.Field):
        if len(expr.chain) != 1 or not isinstance(expr.chain[0], str):
            return set()
        return set() if expr.chain[0] in bound else {expr.chain[0]}
    if isinstance(expr, ast.Lambda):
        if not isinstance(expr.expr, ast.Expr):
            raise _NotProvable("lambda with a block body")
        return _free_names(expr.expr, bound | frozenset(expr.args))
    if isinstance(expr, ast.SelectQuery | ast.SelectSetQuery):
        return set()
    names: set[str] = set()
    for child in _child_exprs(expr):
        names |= _free_names(child, bound)
    return names


def _reachable_definitions(expr: ast.Expr, scope: _Scope) -> list[_Definition]:
    found: dict[_ColumnKey, _Definition] = {}
    pending: list[tuple[ast.Expr, _Scope]] = [(expr, scope)]
    while pending:
        current, current_scope = pending.pop(0)
        try:
            names = sorted(_free_names(current))
        except _NotProvable:
            continue
        for name in names:
            try:
                resolved = _resolve(name, current_scope)
            except _NotProvable:
                continue
            if isinstance(resolved, _Definition) and resolved.key not in found:
                found[resolved.key] = resolved
                pending.append((resolved.expr, resolved.scope))
    return list(found.values())


class _Interpreter:
    """Evaluate a HogQL expression with ClickHouse semantics for the functions that a SHA-1 implementation uses."""

    def __init__(self, input_key: _ColumnKey, message: bytes) -> None:
        self.input_key = input_key
        self.message = message
        self.columns: dict[_ColumnKey, Value] = {}
        self.functions: dict[str, Callable[[list[ast.Expr], _Scope, dict[str, Value]], Value]] = {
            "if": self._if,
            "multiIf": self._multi_if,
            "arrayMap": self._array_map,
            "arrayFold": self._array_fold,
        }

    def eval(self, expr: ast.Expr, scope: _Scope, env: dict[str, Value]) -> Value:
        if isinstance(expr, ast.Constant):
            return self._constant(expr.value)
        if isinstance(expr, ast.Field):
            return self._field(expr, scope, env)
        if isinstance(expr, ast.Alias):
            return self.eval(expr.expr, scope, env)
        if isinstance(expr, ast.Array):
            return [self.eval(item, scope, env) for item in expr.exprs]
        if isinstance(expr, ast.ArrayAccess):
            return _array_element(self.eval(expr.array, scope, env), self.eval(expr.property, scope, env))
        if isinstance(expr, ast.ArithmeticOperation):
            name = _ARITHMETIC_FUNCTIONS[expr.op]
            return _PURE_FUNCTIONS[name]([self.eval(expr.left, scope, env), self.eval(expr.right, scope, env)])
        if isinstance(expr, ast.CompareOperation):
            if expr.op not in _COMPARISONS:
                raise _NotProvable(f"comparison {expr.op}")
            return _compare(expr.op, self.eval(expr.left, scope, env), self.eval(expr.right, scope, env))
        if isinstance(expr, ast.Call) and not expr.params and not expr.distinct:
            if expr.name in self.functions:
                return self.functions[expr.name](expr.args, scope, env)
            if expr.name in _PURE_FUNCTIONS:
                return _PURE_FUNCTIONS[expr.name]([self.eval(arg, scope, env) for arg in expr.args])
        raise _NotProvable(f"unsupported expression {type(expr).__name__}")

    def _constant(self, value: object) -> Value:
        if isinstance(value, bool):
            return _Int(int(value), _UINT8)
        if isinstance(value, int):
            return _Int(value, _literal_type(value))
        if isinstance(value, float):
            return value
        if isinstance(value, str):
            return value.encode()
        raise _NotProvable("constant type")

    def _field(self, expr: ast.Field, scope: _Scope, env: dict[str, Value]) -> Value:
        name = expr.chain[0] if len(expr.chain) == 1 else None
        if not isinstance(name, str):
            raise _NotProvable("qualified field")
        if name in env:
            return env[name]
        resolved = _resolve(name, scope)
        key = resolved.key if isinstance(resolved, _Definition) else resolved
        if key == self.input_key:
            return self.message
        if not isinstance(resolved, _Definition):
            raise _NotProvable("digest reads a column other than its input")
        if key not in self.columns:
            self.columns[key] = self.eval(resolved.expr, resolved.scope, {})
        return self.columns[key]

    def _lambda(self, expr: ast.Expr, arity: int) -> tuple[list[str], ast.Expr]:
        if not isinstance(expr, ast.Lambda) or len(expr.args) != arity or not isinstance(expr.expr, ast.Expr):
            raise _NotProvable("lambda shape")
        return expr.args, expr.expr

    def _if(self, args: list[ast.Expr], scope: _Scope, env: dict[str, Value]) -> Value:
        if len(args) != 3:
            raise _NotProvable("if arity")
        return self._multi_if(args, scope, env)

    def _multi_if(self, args: list[ast.Expr], scope: _Scope, env: dict[str, Value]) -> Value:
        if len(args) % 2 != 1:
            raise _NotProvable("multiIf arity")
        for condition, branch in zip(args[:-1:2], args[1:-1:2]):
            if _as_int(self.eval(condition, scope, env)).value != 0:
                return self.eval(branch, scope, env)
        return self.eval(args[-1], scope, env)

    def _array_map(self, args: list[ast.Expr], scope: _Scope, env: dict[str, Value]) -> Value:
        parameters, body = self._lambda(args[0], len(args) - 1)
        arrays = [_as_array(self.eval(arg, scope, env)) for arg in args[1:]]
        if len({len(array) for array in arrays}) > 1:
            raise _NotProvable("arrayMap over arrays of different sizes")
        return [self.eval(body, scope, {**env, **dict(zip(parameters, items))}) for items in zip(*arrays)]

    def _array_fold(self, args: list[ast.Expr], scope: _Scope, env: dict[str, Value]) -> Value:
        parameters, body = self._lambda(args[0], len(args) - 1)
        arrays = [_as_array(self.eval(arg, scope, env)) for arg in args[1:-1]]
        if len({len(array) for array in arrays}) > 1:
            raise _NotProvable("arrayFold over arrays of different sizes")
        accumulator = self.eval(args[-1], scope, env)
        for items in zip(*arrays):
            accumulator = self.eval(body, scope, {**env, **dict(zip(parameters, (accumulator, *items)))})
        return accumulator


def _as_int(value: Value) -> _Int:
    if not isinstance(value, _Int):
        raise _NotProvable("expected an integer")
    return value


def _as_array(value: Value) -> list:
    if not isinstance(value, list):
        raise _NotProvable("expected an array")
    return value


def _as_bytes(value: Value) -> bytes:
    if not isinstance(value, bytes):
        raise _NotProvable("expected a string")
    return value


def _as_number(value: Value) -> int | float:
    if isinstance(value, _Int):
        return value.value
    if isinstance(value, float):
        return value
    raise _NotProvable("expected a number")


def _array_element(array_value: Value, index_value: Value) -> Value:
    array = _as_array(array_value)
    index = _as_int(index_value).value
    if 1 <= index <= len(array):
        return array[index - 1]
    if -len(array) <= index <= -1:
        return array[index]
    # Out of range, ClickHouse returns the default value of the element type.
    if array and all(isinstance(item, _Int) for item in array):
        return _Int(0, array[0].type)
    raise _NotProvable("array index out of range")


def _additive(args: list[Value], operation: Callable[[float, float], float], always_signed: bool) -> Value:
    left, right = args
    if isinstance(left, float) or isinstance(right, float):
        return float(operation(_as_number(left), _as_number(right)))
    left_int, right_int = _as_int(left), _as_int(right)
    result_type = _IntType(
        signed=always_signed or left_int.type.signed or right_int.type.signed,
        bits=_next_size(max(left_int.type.bits, right_int.type.bits)),
    )
    result = operation(left_int.value, right_int.value)
    if not isinstance(result, int):
        raise _NotProvable("integer arithmetic returned a non-integer")
    return _checked(result, result_type)


def _divide(args: list[Value]) -> Value:
    left, right = (_as_number(arg) for arg in args)
    if right == 0:
        raise _NotProvable("division by zero")
    return float(left) / float(right)


def _int_div(args: list[Value]) -> Value:
    left, right = (_as_int(arg) for arg in args)
    if left.value < 0 or right.value <= 0:
        raise _NotProvable("intDiv outside the non-negative range")
    return _checked(left.value // right.value, left.type)


def _modulo(args: list[Value]) -> Value:
    left, right = (_as_int(arg) for arg in args)
    if left.value < 0 or right.value <= 0:
        raise _NotProvable("modulo outside the non-negative range")
    return _checked(left.value % right.value, right.type)


def _bitwise(args: list[Value], operation: Callable[[int, int], int]) -> Value:
    left, right = (_as_int(arg) for arg in args)
    negative = left.value < 0 or right.value < 0
    signed = left.type.signed or right.type.signed
    if negative:
        # Python applies a bit operation to negative numbers as infinite two's complement, which matches ClickHouse
        # only when the result type is signed and wider than the unsigned operand.
        unsigned_bits = max((arg.type.bits for arg in (left, right) if not arg.type.signed), default=0)
        signed_bits = max(arg.type.bits for arg in (left, right) if arg.type.signed)
        if unsigned_bits >= signed_bits:
            raise _NotProvable("bit operation mixes a negative value with a wide unsigned value")
    result_type = _IntType(signed=signed, bits=max(left.type.bits, right.type.bits))
    return _checked(operation(left.value, right.value), result_type)


def _bit_not(args: list[Value]) -> Value:
    (operand,) = (_as_int(arg) for arg in args)
    if operand.type.signed:
        return _Int(~operand.value, operand.type)
    return _Int(((1 << operand.type.bits) - 1) ^ operand.value, operand.type)


def _bit_shift_left(args: list[Value]) -> Value:
    value, shift = (_as_int(arg) for arg in args)
    if not 0 <= shift.value < value.type.bits:
        raise _NotProvable("shift out of range")
    return _checked(value.value << shift.value, value.type)


def _bit_shift_right(args: list[Value]) -> Value:
    value, shift = (_as_int(arg) for arg in args)
    if not 0 <= shift.value < value.type.bits:
        raise _NotProvable("shift out of range")
    return _Int(value.value >> shift.value, value.type)


_COMPARISONS: dict[ast.CompareOperationOp, Callable[[float, float], bool]] = {
    ast.CompareOperationOp.Eq: lambda a, b: a == b,
    ast.CompareOperationOp.NotEq: lambda a, b: a != b,
    ast.CompareOperationOp.Lt: lambda a, b: a < b,
    ast.CompareOperationOp.LtEq: lambda a, b: a <= b,
    ast.CompareOperationOp.Gt: lambda a, b: a > b,
    ast.CompareOperationOp.GtEq: lambda a, b: a >= b,
}


def _compare(op: ast.CompareOperationOp, left: Value, right: Value) -> Value:
    return _Int(int(_COMPARISONS[op](_as_number(left), _as_number(right))), _UINT8)


def _to_int(args: list[Value]) -> Value:
    (value,) = args
    if isinstance(value, float):
        if not value.is_integer():
            raise _NotProvable("toInt of a fractional float")
        return _checked(int(value), _INT64)
    return _checked(_as_int(value).value, _INT64)


def _floor(args: list[Value]) -> Value:
    (value,) = args
    if isinstance(value, float):
        return float(math.floor(value))
    return _as_int(value)


def _range(args: list[Value]) -> Value:
    bounds = [_as_int(arg) for arg in args]
    if len(bounds) == 1:
        start, end, step = 0, bounds[0].value, 1
    elif len(bounds) == 2:
        start, end, step = bounds[0].value, bounds[1].value, 1
    else:
        start, end, step = (bound.value for bound in bounds)
    if start < 0 or step <= 0:
        raise _NotProvable("range outside the non-negative range")
    element_type = max((bound.type for bound in bounds), key=lambda int_type: int_type.bits)
    return [_checked(item, element_type) for item in range(start, end, step)]


def _array_slice(args: list[Value]) -> Value:
    array = _as_array(args[0])
    offset = _as_int(args[1]).value
    if offset < 1:
        raise _NotProvable("arraySlice with a non-positive offset")
    if len(args) == 2:
        return array[offset - 1 :]
    length = _as_int(args[2]).value
    if length < 0:
        raise _NotProvable("arraySlice with a negative length")
    return array[offset - 1 : offset - 1 + length]


def _array_concat(args: list[Value]) -> Value:
    return [item for arg in args for item in _as_array(arg)]


def _array_with_constant(args: list[Value]) -> Value:
    size = _as_int(args[0]).value
    if size < 0:
        raise _NotProvable("arrayWithConstant with a negative size")
    return [args[1]] * size


def _length(args: list[Value]) -> Value:
    (value,) = args
    if isinstance(value, bytes | list):
        return _Int(len(value), _UINT64)
    raise _NotProvable("length of a non-string")


def _substring(args: list[Value]) -> Value:
    text = _as_bytes(args[0])
    offset, length = (_as_int(arg).value for arg in args[1:])
    if offset < 1 or length < 0:
        raise _NotProvable("substring outside the positive range")
    return text[offset - 1 : offset - 1 + length]


def _ascii(args: list[Value]) -> Value:
    text = _as_bytes(args[0])
    return _Int(text[0] if text else 0, _INT32)


def _identity(args: list[Value]) -> Value:
    (value,) = args
    return value


_ARITHMETIC_FUNCTIONS = {
    ast.ArithmeticOperationOp.Add: "plus",
    ast.ArithmeticOperationOp.Sub: "minus",
    ast.ArithmeticOperationOp.Mult: "multiply",
    ast.ArithmeticOperationOp.Div: "divide",
    ast.ArithmeticOperationOp.Mod: "modulo",
}

_PURE_FUNCTIONS: dict[str, Callable[[list[Value]], Value]] = {
    "plus": lambda args: _additive(args, lambda a, b: a + b, always_signed=False),
    "minus": lambda args: _additive(args, lambda a, b: a - b, always_signed=True),
    "multiply": lambda args: _additive(args, lambda a, b: a * b, always_signed=False),
    "divide": _divide,
    "intDiv": _int_div,
    "modulo": _modulo,
    "bitAnd": lambda args: _bitwise(args, lambda a, b: a & b),
    "bitOr": lambda args: _bitwise(args, lambda a, b: a | b),
    "bitXor": lambda args: _bitwise(args, lambda a, b: a ^ b),
    "bitNot": _bit_not,
    "bitShiftLeft": _bit_shift_left,
    "bitShiftRight": _bit_shift_right,
    "toInt": _to_int,
    "assumeNotNull": _identity,
    "floor": _floor,
    "range": _range,
    "arraySlice": _array_slice,
    "arrayPushBack": lambda args: [*_as_array(args[0]), args[1]],
    "arrayConcat": _array_concat,
    "arrayWithConstant": _array_with_constant,
    "length": _length,
    "substring": _substring,
    "ascii": _ascii,
}


def _sha1_words(message: bytes) -> list[int]:
    return list(struct.unpack(">5I", hashlib.sha1(message).digest()))


def _is_initial_hash(expr: ast.Expr) -> bool:
    if not isinstance(expr, ast.Array) or len(expr.exprs) != len(SHA1_INITIAL_HASH):
        return False
    probe = _Interpreter(_ColumnKey(0, ""), b"")
    empty_scope = _Scope(query=ast.SelectQuery(select=[]), aliases={}, child=None)
    try:
        words = [_as_int(probe.eval(item, empty_scope, {})).value for item in expr.exprs]
    except _NotProvable:
        return False
    return tuple(words) == SHA1_INITIAL_HASH


_PROOF_CACHE_SIZE = 256
_proof_cache: dict[str, bool] = {}


def _computes_sha1(digest: ast.Expr, scope: _Scope, input_key: _ColumnKey, proof_key: str) -> bool:
    # A generated query repeats the same digest expression with new literals elsewhere, so the proof is cached by the
    # structure of the digest and every column it reads, not by the query.
    if proof_key in _proof_cache:
        return _proof_cache[proof_key]
    proven = _run_proof(digest, scope, input_key)
    if len(_proof_cache) >= _PROOF_CACHE_SIZE:
        _proof_cache.clear()
    _proof_cache[proof_key] = proven
    return proven


def _run_proof(digest: ast.Expr, scope: _Scope, input_key: _ColumnKey) -> bool:
    for message in _TEST_MESSAGES:
        interpreter = _Interpreter(input_key, message)
        try:
            words = [_as_int(word).value for word in _as_array(interpreter.eval(digest, scope, {}))]
        except (_NotProvable, RecursionError):
            return False
        if words != _sha1_words(message):
            return False
    return True


def _native_sha1_words(input_name: str) -> ast.Expr:
    # sha1() returns lowercase hex, so each 32-bit word is 8 hex characters. unhex gives the word's bytes in big-endian
    # order and reinterpretAsUInt32 reads little-endian, so the bytes are reversed in between.
    word = "assumeNotNull(toInt(reinterpretAsUInt32(reverse(unhex(substring(sha1({input}), {offset}, 8))))))"
    return parse_expr(
        "[" + ", ".join(word.replace("{offset}", str(1 + 8 * index)) for index in range(len(SHA1_INITIAL_HASH))) + "]",
        placeholders={"input": ast.Field(chain=[input_name])},
    )


@dataclass(slots=True)
class _Candidate:
    node: ast.Call
    scope: _Scope
    lambda_arguments: frozenset[str]


class _CandidateCollector(TraversingVisitor):
    def __init__(self, scopes: dict[int, _Scope]) -> None:
        super().__init__()
        self.scopes = scopes
        self.candidates: list[_Candidate] = []
        self._scope_stack: list[_Scope] = []
        self._lambda_arguments: list[frozenset[str]] = [frozenset()]

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self._scope_stack.append(self.scopes[id(node)])
        super().visit_select_query(node)
        self._scope_stack.pop()

    def visit_lambda(self, node: ast.Lambda) -> None:
        self._lambda_arguments.append(self._lambda_arguments[-1] | frozenset(node.args))
        super().visit_lambda(node)
        self._lambda_arguments.pop()

    def visit_call(self, node: ast.Call) -> None:
        if node.name == "arrayFold" and node.args and _is_initial_hash(node.args[-1]) and self._scope_stack:
            self.candidates.append(
                _Candidate(node=node, scope=self._scope_stack[-1], lambda_arguments=self._lambda_arguments[-1])
            )
            return
        super().visit_call(node)


def _proof_key(candidate: _Candidate, definitions: list[_Definition], input_name: str) -> str:
    return repr(
        (
            input_name,
            clear_locations(candidate.node),
            [(definition.key.name, clear_locations(definition.expr)) for definition in definitions],
        )
    )


def _replace_node(root: ast.AST, target: ast.Expr, replacement: ast.Expr) -> bool:
    for field in dataclasses.fields(root):
        if field.name == "type":
            continue
        value = getattr(root, field.name)
        if value is target:
            setattr(root, field.name, replacement)
            return True
        if isinstance(value, ast.AST) and _replace_node(value, target, replacement):
            return True
        if isinstance(value, list):
            for index, item in enumerate(value):
                if item is target:
                    value[index] = replacement
                    return True
                if isinstance(item, ast.AST) and _replace_node(item, target, replacement):
                    return True
        if isinstance(value, dict):
            for item in value.values():
                if isinstance(item, ast.AST) and _replace_node(item, target, replacement):
                    return True
    return False


def _rewrite_candidate(root: ast.AST, candidate: _Candidate) -> bool:
    # The interpreter evaluates the digest on its own, so a digest that reads an enclosing lambda's arguments cannot
    # be evaluated, and a replacement that names its input inside such a lambda could bind to an argument instead.
    if _free_names(candidate.node) & candidate.lambda_arguments:
        return False
    definitions = _reachable_definitions(candidate.node, candidate.scope)
    for definition in definitions:
        # HogQL prints every concat argument inside ifNull(..., ''), so a concat column is never NULL. The native
        # SHA1() of NULL is NULL, while the hand-written digest of NULL is some fixed array, so a nullable input
        # would change results.
        if not (isinstance(definition.expr, ast.Call) and definition.expr.name.lower() == "concat"):
            continue
        if definition.key.name in candidate.lambda_arguments:
            continue
        visible = _resolve(definition.key.name, candidate.scope)
        if not isinstance(visible, _Definition) or visible.key != definition.key:
            continue
        proof_key = _proof_key(candidate, definitions, definition.key.name)
        if _computes_sha1(candidate.node, candidate.scope, definition.key, proof_key):
            return _replace_node(root, candidate.node, _native_sha1_words(definition.key.name))
    return False


def rewrite_handwritten_sha1(node: ast.AST) -> bool:
    """Rewrite every provable hand-written SHA-1 digest in `node` in place, and report whether any changed."""
    if not _contains_initial_hash_word(node):
        return False
    scope_collector = _ScopeCollector()
    scope_collector.visit(node)
    candidate_collector = _CandidateCollector(scope_collector.scopes)
    candidate_collector.visit(node)
    rewritten = False
    for candidate in candidate_collector.candidates:
        try:
            rewritten = _rewrite_candidate(node, candidate) or rewritten
        except _NotProvable:
            continue
    return rewritten


class _InitialHashWordFinder(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = False

    def visit_constant(self, node: ast.Constant) -> None:
        if node.value == SHA1_INITIAL_HASH[0] and type(node.value) is int:
            self.found = True


def _contains_initial_hash_word(node: ast.AST) -> bool:
    finder = _InitialHashWordFinder()
    finder.visit(node)
    return finder.found
