import unicodedata
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Invisible characters outside Unicode category C: variation selectors (Mn) and blank Hangul fillers (Lo).
_INVISIBLE_NON_CONTROL = frozenset(
    [*map(chr, range(0xFE00, 0xFE10)), *map(chr, range(0xE0100, 0xE01F0)), "\u115f", "\u1160", "\u3164", "\uffa0"]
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
                if char not in "\n\t" and (unicodedata.category(char)[0] == "C" or char in _INVISIBLE_NON_CONTROL)
            }
        )
        if hidden:
            raise ValueError(f"hidden characters: {', '.join(hidden)}")
        return text


class ScenarioFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1]
    reviewed: bool = True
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
    if not scenario_file.reviewed:
        raise ValueError(
            f"{path} was generated and nobody has reviewed it: read each scenario, then set `reviewed: true`"
        )
    return scenario_file
