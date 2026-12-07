import unicodedata
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Unicode's Default_Ignorable_Code_Point property, which renderers draw as nothing. The standard
# library has no lookup for it, and some of it sits outside category C.
_DEFAULT_IGNORABLE = frozenset(
    chr(point)
    for first, last in (
        (0x00AD, 0x00AD),
        (0x034F, 0x034F),
        (0x061C, 0x061C),
        (0x115F, 0x1160),
        (0x17B4, 0x17B5),
        (0x180B, 0x180F),
        (0x200B, 0x200F),
        (0x202A, 0x202E),
        (0x2060, 0x206F),
        (0x3164, 0x3164),
        (0xFE00, 0xFE0F),
        (0xFEFF, 0xFEFF),
        (0xFFA0, 0xFFA0),
        (0xFFF0, 0xFFF8),
        (0x1BCA0, 0x1BCA3),
        (0x1D173, 0x1D17A),
        (0xE0000, 0xE0FFF),
    )  # fmt: skip
    for point in range(first, last + 1)
)


class Scenario(BaseModel):
    """A request an agent should be able to complete against an MCP server."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=64)
    intent: str = Field(min_length=10)
    success_criteria: str = Field(min_length=10)
    expected_tools: tuple[str, ...] = ()
    # A scenario drafted from recorded usage can quote a customer, which limits where its text may be sent.
    source: Literal["hand_written", "recorded"] = "hand_written"

    @field_validator("intent", "success_criteria")
    @classmethod
    def _no_hidden_characters(cls, text: str) -> str:
        # The agent receives every character, so a reviewer must be able to see every character.
        hidden = sorted(
            {
                f"U+{ord(char):04X}"
                for char in text
                if char not in "\n\t" and (unicodedata.category(char)[0] == "C" or char in _DEFAULT_IGNORABLE)
            }
        )
        if hidden:
            raise ValueError(f"hidden characters: {', '.join(hidden)}")
        return text


class ScenarioFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1]
    # A hand-written file may leave this out, because its author read it. A file holding recorded text may not.
    reviewed: bool | None = None
    scenarios: tuple[Scenario, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> "ScenarioFile":
        ids = [scenario.id for scenario in self.scenarios]
        duplicates = sorted({scenario_id for scenario_id in ids if ids.count(scenario_id) > 1})
        if duplicates:
            raise ValueError(f"duplicate scenario ids: {', '.join(duplicates)}")
        return self


def load_scenarios(path: Path) -> ScenarioFile:
    scenario_file = ScenarioFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    recorded = any(scenario.source == "recorded" for scenario in scenario_file.scenarios)
    if scenario_file.reviewed is False or (recorded and scenario_file.reviewed is None):
        raise ValueError(
            f"{path} was generated and nobody has reviewed it: read each scenario, then set `reviewed: true`"
        )
    return scenario_file
