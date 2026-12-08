import copy
import json
from pathlib import Path
from typing import Any

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.hogql.compiler.bytecode import to_bytecode
from posthog.hogql.compiler.bytecode_signing import (
    canonical_json,
    count_unsigned_programs,
    sign_bytecode,
    sign_compiled_bytecode,
    verify_bytecode,
)

VECTORS = json.loads((Path(__file__).parent / "bytecode_signing_vectors.json").read_text())
KEY = "current-key"
OLD_KEY = "previous-key"


def _plain(value: Any) -> Any:
    # What a request body or a stored row parses to.
    return json.loads(json.dumps(value))


@override_settings(HOG_BYTECODE_SIGNING_KEYS=[KEY])
class TestBytecodeSigning(SimpleTestCase):
    @parameterized.expand([(case["name"], case) for case in VECTORS["cases"]])
    def test_matches_the_node_verifier(self, _name: str, case: dict) -> None:
        # nodejs/src/cdp/utils/hog-bytecode-signature.test.ts checks the same file.
        assert canonical_json(case["bytecode"]) == case["canonical"]
        assert sign_bytecode(case["scope"], case["bytecode"], [VECTORS["key"]]) == case["signature"]

    def test_signs_only_what_the_compiler_built(self) -> None:
        compiled = to_bytecode("event = '$pageview'")
        node = {
            "filters": {"bytecode": compiled},
            "client": {"bytecode": _plain(compiled)},
            "inputs": {
                "url": {"bytecode": {"a": to_bytecode("1"), "b": 5}},
                "mixed": {"bytecode": {"a": to_bytecode("1"), "b": _plain(to_bytecode("2"))}},
                "tuple": {"bytecode": [to_bytecode("1"), (_plain(to_bytecode("2")),)]},
            },
        }
        sign_compiled_bytecode(1, node)

        assert verify_bytecode(1, node["filters"]["bytecode"], node["filters"]["bytecode_sig"])
        assert verify_bytecode(1, node["inputs"]["url"]["bytecode"], node["inputs"]["url"]["bytecode_sig"])
        assert "bytecode_sig" not in node["client"]
        assert "bytecode_sig" not in node["inputs"]["mixed"]
        assert "bytecode_sig" not in node["inputs"]["tuple"]
        assert count_unsigned_programs(1, [node]) == 3

    @parameterized.expand(
        [
            ("under_an_inputs_key", lambda inputs: {"inputs": inputs}, 0),
            ("as_secret_step_inputs", lambda inputs: {"step_1": inputs}, 2),
        ]
    )
    def test_signs_inputs_named_like_the_signature_keys(self, _name: str, wrap: Any, depth: int) -> None:
        inputs = {
            "bytecode": {"value": "{event}", "bytecode": to_bytecode("1")},
            "bytecode_sig": {"value": "{person}", "bytecode": to_bytecode("2")},
        }
        node = wrap(inputs)
        sign_compiled_bytecode(1, node, input_map_depth=depth)

        assert sorted(inputs) == ["bytecode", "bytecode_sig"]
        for record in inputs.values():
            assert verify_bytecode(1, record["bytecode"], record["bytecode_sig"]), record
        assert count_unsigned_programs(1, [node], input_map_depth=depth) == 0

    @parameterized.expand(
        [
            ("unchanged on the same team", 1, lambda b: b, True),
            ("moved to another team", 2, lambda b: b, False),
            ("edited after signing", 1, lambda b: [*b[:-1], 99], False),
        ]
    )
    def test_a_stored_signature_verifies_only_while_it_holds(self, _name, team_id, change, valid) -> None:
        compiled = to_bytecode("event = '$pageview'")
        stored = _plain({"bytecode": compiled, "bytecode_sig": sign_bytecode(1, compiled)})
        stored["bytecode"] = change(stored["bytecode"])

        sign_compiled_bytecode(team_id, stored)

        assert verify_bytecode(team_id, stored["bytecode"], stored.get("bytecode_sig")) is valid
        assert count_unsigned_programs(team_id, [stored]) == (0 if valid else 1)

    def test_rotation(self) -> None:
        bytecode = _plain(to_bytecode("1"))
        with override_settings(HOG_BYTECODE_SIGNING_KEYS=[OLD_KEY]):
            old_signature = sign_bytecode(1, bytecode)

        with override_settings(HOG_BYTECODE_SIGNING_KEYS=[KEY, OLD_KEY]):
            assert verify_bytecode(1, bytecode, old_signature)
            assert sign_bytecode(1, bytecode) != old_signature
        assert not verify_bytecode(1, bytecode, old_signature)

    @override_settings(HOG_BYTECODE_SIGNING_KEYS=[])
    def test_without_a_key_signs_nothing(self) -> None:
        node: dict[str, Any] = {"bytecode": to_bytecode("1")}

        sign_compiled_bytecode(1, node)

        assert "bytecode_sig" not in node

    @parameterized.expand([("no key", []), ("only an older key", [OLD_KEY])])
    def test_a_process_missing_the_signing_key_keeps_stored_signatures(self, _name, process_keys) -> None:
        compiled = to_bytecode("event = '$pageview'")
        with override_settings(HOG_BYTECODE_SIGNING_KEYS=[KEY, OLD_KEY]):
            signature = sign_bytecode(1, compiled)
        stored = _plain(
            {
                "filters": {"bytecode": compiled, "bytecode_sig": signature},
                "inputs": {"payload": {"value": {"bytecode": [1], "bytecode_sig": "user data"}}},
            }
        )

        with override_settings(HOG_BYTECODE_SIGNING_KEYS=process_keys):
            sign_compiled_bytecode(1, stored)

        assert stored["filters"]["bytecode_sig"] == signature
        assert stored["inputs"]["payload"]["value"] == {"bytecode": [1], "bytecode_sig": "user data"}

    def test_leaves_unsigned_a_number_json_cannot_hold(self) -> None:
        node = {"bytecode": {"url": to_bytecode("1"), "big": 10**400}}

        sign_compiled_bytecode(1, node)

        assert "bytecode_sig" not in node

    def test_leaves_unsigned_bytecode_nested_too_deep_to_encode(self) -> None:
        program = to_bytecode("1")
        value: Any = program
        for _ in range(5000):
            value = [value]
        node = {"bytecode": value}

        sign_compiled_bytecode(1, node)

        assert "bytecode_sig" not in node

    def test_a_copy_of_compiled_bytecode_is_still_compiled(self) -> None:
        node = {"bytecode": copy.deepcopy(to_bytecode("1"))}

        sign_compiled_bytecode(1, node)

        assert verify_bytecode(1, node["bytecode"], node["bytecode_sig"])
