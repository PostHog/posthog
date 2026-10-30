import re
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from django.test import SimpleTestCase

from openai import OpenAI

from products.semantic_autocapture.backend.facade import api
from products.semantic_autocapture.backend.facade.contracts import InteractionSignature
from products.semantic_autocapture.backend.logic import interpretation

CLICKED_AT = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


class _FakeGateway:
    """Answers each batch from the numbers in the sentences, so misaligned results are visible."""

    def __init__(self, skip_index: int | None = None) -> None:
        self.batches: list[int] = []
        self.prompts: list[str] = []
        self.skip_index = skip_index
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def with_options(self, **_: Any) -> "_FakeGateway":
        return self

    def _create(self, **kwargs: Any) -> Any:
        prompt = kwargs["messages"][-1]["content"]
        self.prompts.append(prompt)
        lines = [line for line in prompt.split("Elements:", 1)[-1].splitlines() if line[:1].isdigit()]
        self.batches.append(len(lines))
        items = []
        for line in lines:
            index = int(line.split(".", 1)[0])
            if index == self.skip_index:
                continue
            number = int(re.search(r'labeled "Button (\d+)"', line).group(1))  # type: ignore[union-attr]
            items.append(
                {
                    "index": index,
                    "intent": f"Press button {number}" if number % 7 else "junk the model wrote anyway",
                    "event_name": "" if number == 13 else f"Button {number} Pressed!",
                    "nameable": number % 7 != 0,
                }
            )
        content = json.dumps({"items": items})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _signature(number: int) -> InteractionSignature:
    return InteractionSignature(
        path="/project/:id/settings",
        event_type="click",
        target_tag="button",
        label=f"Button {number}",
        data_attr="",
        href="",
        clicks=1,
        people=1,
        first_seen=CLICKED_AT,
        last_seen=CLICKED_AT,
        sample_chain="",
        sample_url="",
    )


class TestInterpretSignatures(SimpleTestCase):
    def test_batches_stay_aligned_and_names_are_normalized(self) -> None:
        gateway = _FakeGateway()
        signatures = [_signature(number) for number in range(30)]

        result = interpretation.interpret_signatures(team_id=1, signatures=signatures, client=cast(OpenAI, gateway))

        assert gateway.batches == [25, 5]
        assert "already in use" not in gateway.prompts[0]
        assert '- button_1_pressed: Click button labeled "Button 1"' in gateway.prompts[1]
        assert "button_7_pressed" not in gateway.prompts[1]
        assert [item.sentence for item in result] == [api.render_signature(s) for s in signatures]
        assert [item.intent for item in result if item.nameable] == [
            f"Press button {number}" for number in range(30) if number % 7 and number != 13
        ]
        assert result[1].event_name == "button_1_pressed"
        assert (result[7].nameable, result[7].intent, result[7].event_name) == (False, "", "")
        assert (result[13].nameable, result[13].intent, result[13].event_name) == (False, "", "")

    def test_a_skipped_signature_is_an_error_not_a_shift(self) -> None:
        gateway = _FakeGateway(skip_index=3)

        with self.assertRaisesMessage(ValueError, "signatures [3]"):
            interpretation.interpret_signatures(
                team_id=1, signatures=[_signature(number) for number in range(5)], client=cast(OpenAI, gateway)
            )
