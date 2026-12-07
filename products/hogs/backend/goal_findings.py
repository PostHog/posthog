import re
from collections.abc import Collection
from typing import Annotated, Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from products.hogs.backend.topic_domain.context import build_repository_keys

NO_DIGITS = r"^[^\d]*$"
UNIVERSAL_CLAIMS = ("no other", "only", "never", "always", "every", "nobody", "none")
UNIVERSAL_CLAIM = re.compile(r"\b(?:" + "|".join(word.replace(" ", r"\s+") for word in UNIVERSAL_CLAIMS) + r")\b", re.I)
INTERNAL_TERM = re.compile(r"\bfrozen\b", re.I)
CAUSE_LIMIT = 140
NOT_PROVEN_LIMIT = 120
QUESTION_LIMIT = 140
RESEARCH_VERBS = frozenset({"check", "verify", "investigate", "look", "confirm", "review"})
PRODUCT_STEP_DESCRIPTION = (
    "Describe one concrete product change. Include any condition that limits when it applies. "
    "Leave out opening a pull request, merging, and review."
)
PRODUCT_STEP_PROCESS = re.compile(r"\b(?:draft pull request|leave merging|the owner)\b", re.I)
DETAILS_LIMIT = 600
DIMENSION_NAMES = {"plan": "Plan", "app_version": "App version", "utm_source": "Campaign source"}
DIMENSIONS = r"(?:browser|os|country|plan|app_version|utm_source) = "
type Sentence = Annotated[str, StringConstraints(min_length=1, max_length=400, pattern=NO_DIGITS)]
type Key = Annotated[str, StringConstraints(min_length=1, max_length=250)]
type SecondaryEffect = Literal["none", "may improve", "may worsen"]
type ProductEffect = Literal["moves_measure", "fixes_tracking", "adds_data"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Idea(Record):
    kind: Literal["ask_person", "look_deeper", "change_product"]
    text: Sentence
    segment_row_id: Key
    secondary_effects: dict[str, SecondaryEffect]
    effect: ProductEffect | None = None
    basis_id: Key | None = None


class Finding(Record):
    trigger_id: Key
    cause: Annotated[str, StringConstraints(min_length=1, max_length=CAUSE_LIMIT, pattern=NO_DIGITS)]
    evidence: list[Key] = Field(max_length=4)
    not_proven: Annotated[str, StringConstraints(min_length=1, max_length=NOT_PROVEN_LIMIT, pattern=NO_DIGITS)]
    details: Annotated[str, StringConstraints(max_length=DETAILS_LIMIT, pattern=NO_DIGITS)] | None = None
    idea: Idea | None = None


class FindingRefused(ValueError):
    pass


def product_change_schema(basis_ids: Collection[str]) -> dict:
    schema = Idea.model_json_schema()
    return {
        "type": "object",
        "properties": {
            "text": {**schema["$defs"]["Sentence"], "description": PRODUCT_STEP_DESCRIPTION},
            "effect": schema["$defs"]["ProductEffect"],
            "basis_id": {"type": "string", "enum": sorted(basis_ids)},
        },
        "required": ["text", "effect", "basis_id"],
        "additionalProperties": False,
    }


def output_schema(
    trigger_id: str,
    rows: list[dict],
    secondary_ids: set[str],
    *,
    allow_idea: bool,
    basis_ids: Collection[str],
    final_round: bool = False,
    answered_no: bool = False,
) -> dict:
    schema = Finding.model_json_schema()
    properties = schema["properties"]
    properties["trigger_id"]["const"] = trigger_id
    row_ids = [row["id"] for row in rows]
    if row_ids:
        properties["evidence"]["items"]["enum"] = row_ids
    else:
        properties["evidence"]["maxItems"] = 0
    properties["evidence"]["uniqueItems"] = True
    idea_schema = schema["$defs"]["Idea"]
    idea = idea_schema["properties"]
    idea_schema["allOf"] = [
        {
            "if": {"properties": {"kind": {"const": "ask_person"}}},
            "then": {"properties": {"text": {"maxLength": QUESTION_LIMIT}}},
        },
        {
            "if": {"properties": {"kind": {"const": "change_product"}}},
            "then": {
                "required": ["effect", "basis_id"],
                "properties": {
                    "effect": {"type": "string"},
                    "basis_id": {"enum": sorted(basis_ids)} if basis_ids else {"type": "string"},
                    "text": {"description": PRODUCT_STEP_DESCRIPTION},
                },
            },
            "else": {"properties": {"effect": {"type": "null"}, "basis_id": {"type": "null"}}},
        },
    ]
    kinds = ["ask_person", "look_deeper", "change_product"]
    if final_round and not answered_no:
        kinds = ["change_product"]
    elif answered_no:
        kinds = ["ask_person", "change_product"]
    if not basis_ids and "change_product" in kinds:
        kinds.remove("change_product")
    if row_ids and allow_idea and kinds:
        idea["segment_row_id"]["enum"] = row_ids
        idea["kind"]["enum"] = kinds
    else:
        properties["idea"] = {"type": "null"}
    effects = {"enum": ["none", "may improve", "may worsen"]}
    idea["secondary_effects"] = {
        "type": "object",
        "properties": dict.fromkeys(sorted(secondary_ids), effects),
        "required": sorted(secondary_ids),
        "additionalProperties": False,
    }
    return schema


def measurement_gap(row: dict, mode: str) -> float | None:
    if mode == "opportunity":
        return row.get("level_gap")
    if row["property"] == "funnel_step":
        return row["after"] - row["before"]
    return row.get("gap")


def fmt_value(value: float, unit: str) -> str:
    if unit == "ratio":
        return f"{100 * value:,.2f}".rstrip("0").rstrip(".") + "%"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def evidence_for(rows: list[dict], trigger: dict, insight: dict) -> list[dict]:
    before, after = (trigger["comparison"][key] for key in ("before", "after"))
    return [
        {
            "what": (
                f"Funnel step {row['value']}"
                if row["property"] == "funnel_step"
                else f"{row['property']} = {row['value']}"
            ),
            "period": f"{before['start']} to {before['end']} vs. {after['start']} to {after['end']}",
            "before": row["before"],
            "after": row["after"],
            "gap": measurement_gap(row, trigger["mode"]),
            "rest_after": row.get("rest_after") if trigger["mode"] == "opportunity" else None,
            "unit": row["unit"],
            "segment_row_id": row["id"],
            "query": insight["short_id"],
        }
        for row in rows
    ]


def merge_evidence(evidence: list[dict]) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for row in evidence:
        key = (row["before"], row["after"], row["period"], row["unit"])
        groups.setdefault(key, []).append(row)
    merged = []
    for row, *others in groups.values():
        if others:
            same_values = ", ".join(item["what"] for item in others)
            gap = row["gap"] if all(item["gap"] == row["gap"] for item in others) else None
            row = {**row, "what": f"{row['what']} (same values for {same_values})", "gap": gap}
        merged.append(row)
    return merged


def describe_evidence(evidence: list[dict], *, recorded_events: bool = False) -> str:
    sentences = []
    for row in evidence:
        before, after = row["before"], row["after"]
        unit = row["unit"]
        label, _, same_values = row["what"].partition(" (same values for ")
        dimension, _, value = label.partition(" = ")
        if not value:
            subject = f"{label} "
        elif dimension in ("browser", "os"):
            subject = f"On {value}, the recorded event count " if recorded_events else f"On {value} it "
        elif dimension == "country":
            subject = f"For {value}, {'the recorded event count' if recorded_events else 'it'} "
        else:
            subject = f"{segment_label(label)}{' had a recorded event count that' if recorded_events else ''} "
        if before == after:
            sentences.append(f"{subject}stayed at {fmt_value(after, unit)}.")
        else:
            sentences.append(f"{subject}moved from {fmt_value(before, unit)} to {fmt_value(after, unit)}.")
        if same_values:
            labels = segment_labels(same_values.removesuffix(")"))
            sentences.append(f"The same values were recorded for {labels}.")
        elif len(evidence) == 1 and (rest := row.get("rest_after")) is not None:
            sentences.append(f"In the latest period, it was {fmt_value(rest, unit)} outside that group.")
    return " ".join(sentences)


def segment_label(label: str) -> str:
    dimension, _, value = label.partition(" = ")
    if not value:
        return label
    display = DIMENSION_NAMES.get(dimension)
    return f"{display}: {value}" if display else value


def segment_labels(text: str) -> str:
    return ", ".join(segment_label(label) for label in re.split(rf", (?={DIMENSIONS})", text))


def evidence_label(what: str) -> str:
    label, _, same_values = what.partition(" (same values for ")
    if not same_values:
        return segment_label(label)
    labels = segment_labels(same_values.removesuffix(")"))
    return f"{segment_label(label)} (same values for {labels})"


def plain_research_text(text: str) -> str:
    return re.sub(r"\bfrozen (?:segment )?(?:rows|data|table)\b", "data", text, flags=re.I)


def proposal_impact(goal: dict | None, effect: str | None) -> str:
    if not goal or not goal.get("insight"):
        return ""
    name = goal["insight"]["name"]
    if effect == "adds_data":
        return "Adds data for the next check. The measure will not move."
    if effect == "fixes_tracking":
        return f"Should restore missing events for {name}."
    if effect != "moves_measure":
        return "This change supports the goal."
    if goal["better_when"] == "down":
        if name.lower().endswith(" failure count"):
            name = name[: -len(" failure count")] + " failures"
        return f"Should lower {name}."
    if goal["better_when"] == "up":
        return f"Should raise {name}."
    return f"Should help keep {name} steady."


def proposal_label(goal: dict | None, effect: str | None, basis_kind: str | None) -> str:
    impact = proposal_impact(goal, effect)
    basis = {
        "owner_fact": "Based on what you told me.",
        "finished_check": "Based on the finished check.",
        "report": "Based on the report.",
    }.get(basis_kind, "")
    return " ".join(line for line in (impact, basis) if line)


def _measured(row: dict, mode: str) -> bool:
    if row["before"] is None or row["after"] is None:
        return False
    gap = measurement_gap(row, mode)
    return bool(gap is not None and abs(gap) >= (0.0001 if row["unit"] == "ratio" else 0.01))


def validate_product_step(text: str) -> None:
    if not text.strip() or len(text) > 400 or not re.fullmatch(NO_DIGITS, text):
        raise FindingRefused("The idea.text field must describe one product change without digits.")
    if PRODUCT_STEP_PROCESS.search(text):
        raise FindingRefused("The idea.text field must describe the product change without pull request instructions.")
    if word := re.match(r"[\W_]*([a-z]+)", text, re.I):
        if word[1].casefold() in RESEARCH_VERBS:
            raise FindingRefused("The idea.text field must start with a change verb, such as Add, Fix, or Restore.")


def read_finding(
    payload: dict,
    trigger: dict,
    shown_ids: list[str],
    secondary_ids: set[str],
    *,
    basis_ids: Collection[str],
    answered_no: bool = False,
) -> Finding:
    try:
        finding = Finding.model_validate(payload)
    except ValidationError as error:
        issue = error.errors(include_url=False, include_input=False)[0]
        fields = {
            "trigger_id",
            "cause",
            "evidence",
            "not_proven",
            "details",
            "idea",
            "kind",
            "text",
            "segment_row_id",
            "secondary_effects",
            "effect",
            "basis_id",
        }
        field = ".".join(part for part in issue["loc"] if isinstance(part, str) and part in fields) or "payload"
        if issue["type"] == "string_too_long":
            raise FindingRefused(
                f"The {field} field must be at most {issue['ctx']['max_length']} characters."
            ) from error
        rule = {
            "string_pattern_mismatch": "must not contain digits",
            "missing": "is required",
            "string_type": "must be text",
            "string_too_short": "must contain text",
            "list_type": "must be a list",
            "too_long": "allows up to four row IDs",
            "literal_error": "must use one of the allowed values",
            "extra_forbidden": "contains a field outside the schema",
        }.get(issue["type"], "must match the expected format")
        raise FindingRefused(f"The {field} field {rule}.") from error
    ids = set(finding.evidence)
    if finding.trigger_id != trigger["id"]:
        raise FindingRefused("The trigger_id field must match the current trigger.")
    if len(ids) != len(finding.evidence):
        raise FindingRefused("The evidence field must use each row ID at most once.")
    if not ids <= set(shown_ids):
        raise FindingRefused("The evidence field must use row IDs from the data.")
    if finding.cause.isspace():
        raise FindingRefused("The cause field must contain text.")
    if finding.not_proven.isspace():
        raise FindingRefused("The not_proven field must contain text.")
    if (ids or finding.idea) and (claim := UNIVERSAL_CLAIM.search(finding.cause)):
        raise FindingRefused(
            f"The cause field must describe the selected rows without universal or absence claims (found “{claim[0]}”)."
        )
    idea = finding.idea
    for field, text in (
        ("cause", finding.cause if ids or idea else ""),
        ("not_proven", finding.not_proven),
        ("details", finding.details or ""),
        ("idea.text", idea.text if idea else ""),
    ):
        if INTERNAL_TERM.search(text):
            raise FindingRefused(f"The {field} field must use plain language (use “the data” instead of “frozen”).")
    if idea:
        if idea.text.isspace():
            raise FindingRefused("The idea.text field must contain text.")
        if idea.kind == "change_product" and idea.effect is None:
            raise FindingRefused("The idea.effect field is required for a product change.")
        if idea.kind == "change_product" and idea.basis_id not in basis_ids:
            raise FindingRefused(
                "The idea.basis_id field must name a saved owner fact or finished check from this run."
            )
        if idea.kind == "change_product":
            validate_product_step(idea.text)
        if idea.kind != "change_product" and idea.effect is not None:
            raise FindingRefused("The idea.effect field is only for a product change.")
        if idea.kind != "change_product" and idea.basis_id is not None:
            raise FindingRefused("The idea.basis_id field is only for a product change.")
        if answered_no and idea.kind == "look_deeper":
            raise FindingRefused(
                "The idea.kind field must ask the person or propose a change after an unanswered check."
            )
        if idea.kind == "ask_person" and len(idea.text) > QUESTION_LIMIT:
            raise FindingRefused(f"The idea.text field must be at most {QUESTION_LIMIT} characters for ask_person.")
        if trigger["mode"] == "measure":
            raise FindingRefused("The idea field must be empty on a measurement run.")
        if set(idea.secondary_effects) != secondary_ids:
            raise FindingRefused("The idea.secondary_effects field must cover exactly the listed secondary goals.")
        if idea.segment_row_id not in shown_ids:
            raise FindingRefused("The idea.segment_row_id field must use a row ID from the data.")
        if idea.segment_row_id not in ids:
            finding.evidence = [*finding.evidence[:3], idea.segment_row_id]
    return finding


def material_rows(finding: Finding, trigger: dict) -> list[dict]:
    rows = {row["id"]: row for row in trigger["segments"]}
    return [rows[key] for key in finding.evidence if key in rows and _measured(rows[key], trigger["mode"])]


def idea_for(idea: Idea, evidence: dict) -> dict:
    return {
        "kind": idea.kind,
        "step": idea.text,
        "segment_key": idea.segment_row_id,
        "secondary_effects": idea.secondary_effects,
        "gap": evidence["gap"],
        "gap_unit": evidence["unit"],
        "gap_label": "",
        **({"effect": idea.effect} if idea.effect else {}),
    }


def proposal_for(state: dict, trigger: dict, goal: dict, idea: dict, brief: str, basis: dict) -> dict | None:
    if any(
        p.get("kind") == "change_product" and p["goal_id"] == goal["id"] and p["segment_key"] == idea["segment_key"]
        for p in state.get("goal_proposals", {}).values()
    ):
        return None
    repos = build_repository_keys(state)
    baseline = goal.get("baseline")
    return {
        **idea,
        "gap_label": proposal_label(goal, idea.get("effect"), basis["kind"]),
        "basis_id": basis["id"],
        "basis_kind": basis["kind"],
        "id": str(uuid5(UUID(trigger["id"]), "proposal")),
        "trigger_id": trigger["id"],
        "goal_id": goal["id"],
        "goal_revision": goal["revision"],
        "comparison": trigger["comparison"],
        **(
            {"normal_range": [baseline["center"] - baseline["band"], baseline["center"] + baseline["band"]]}
            if baseline
            else {}
        ),
        "where": f"repository:{repos[0]}" if len(repos) == 1 else None,
        "brief": brief,
        "status": "open",
        "task_id": None,
        "outcome_fact_id": None,
    }
