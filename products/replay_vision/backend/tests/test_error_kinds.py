from parameterized import parameterized

from products.replay_vision.backend.error_kinds import (
    ConsentKind,
    ErrorKind,
    ErrorReason,
    FailureKind,
    IneligibleSessionKind,
    encode_error_reason,
    parse_error_reason,
)


class TestErrorReason:
    @parameterized.expand([(kind.value, kind) for kind in (*FailureKind, *IneligibleSessionKind, *ConsentKind)])
    def test_every_stored_kind_round_trips(self, _name: str, kind: ErrorKind) -> None:
        stored = encode_error_reason(kind, "a: message")

        assert stored == f"{kind.value}:a: message"
        assert parse_error_reason(stored) == ErrorReason(kind=kind, raw_kind=kind.value, message="a: message")

    @parameterized.expand(
        [
            ("unknown_kind", "retired_kind:detail", ErrorReason(kind=None, raw_kind="retired_kind", message="detail")),
            ("no_colon", "too_short", ErrorReason(kind=None, raw_kind="too_short", message="")),
            ("leading_colon", ":detail", ErrorReason(kind=None, raw_kind="", message="detail")),
            ("empty", "", ErrorReason(kind=None, raw_kind="", message="")),
        ]
    )
    def test_legacy_or_unknown_text_parses_without_a_kind(self, _name: str, stored: str, expected: ErrorReason) -> None:
        assert parse_error_reason(stored) == expected
