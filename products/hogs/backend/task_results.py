import re

from products.hogs.backend.source_links import normalize_reply_links
from products.hogs.backend.topic_domain.common import QUESTION_MAX_LENGTH, split_question

BUILD_OUTCOMES = ("change_ready", "no_change", "blocked", "incomplete")
RESEARCH_ANSWERS = ("yes", "partly", "no")
RESEARCH_BASES = ("data", "owner_statement", "both")
INFORMATION_LIMIT = 150


def task_output_schema(item: dict) -> dict:
    properties = {
        "reply": {"type": "string", "description": "What you found when the task can finish."},
        "needs_input": {"type": "boolean"},
        "question": {
            "type": "string",
            "minLength": 1,
            "maxLength": QUESTION_MAX_LENGTH,
            "description": "The one thing you need from the person, one sentence.",
        },
        "details": {"type": "string", "description": "What you checked, optional. Markdown is allowed."},
    }
    if item.get("proposal_id"):
        for name in ("reply", "needs_input", "question"):
            properties.pop(name)
        properties.update(
            outcome={
                "type": "string",
                "enum": list(BUILD_OUTCOMES),
                "description": "Use blocked with a reason if you cannot install dependencies or publish.",
            },
            pr_url={"type": "string", "description": "Required for change_ready. Link the pull request you opened."},
            reason={
                "type": "string",
                "description": "One sentence about why the work is blocked, incomplete, or unnecessary.",
            },
        )
        required = ["outcome"]
    else:
        properties.update(
            conclusion={"type": "string", "description": "What the check found in one or two sentences."},
            answered={"type": "string", "enum": list(RESEARCH_ANSWERS)},
            basis={
                "type": "string",
                "enum": list(RESEARCH_BASES),
                "description": "What supports the conclusion: data, what the person told you, or both.",
            },
        )
        if item.get("research_trigger"):
            for name in ("reply", "needs_input", "question"):
                properties.pop(name)
            properties["result_type"] = {
                "type": "string",
                "enum": ["conclusion", "needs_information"],
                "description": "Choose conclusion when you can report a result, or needs_information when the person must answer.",
            }
            properties["information_needed"] = {
                "type": "string",
                "minLength": 1,
                "maxLength": INFORMATION_LIMIT,
                "description": "Name one missing detail, such as the screen the replay reached.",
            }
            return {
                "type": "object",
                "properties": properties,
                "required": ["result_type"],
                "additionalProperties": False,
                "if": {"properties": {"result_type": {"const": "conclusion"}}},
                "then": {"required": ["conclusion", "answered", "basis"], "properties": {"information_needed": False}},
                "else": {
                    "required": ["information_needed"],
                    "properties": {"conclusion": False, "answered": False, "basis": False},
                },
            }
        required = ["needs_input"]
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def output_instructions(item: dict) -> str:
    if item.get("proposal_id"):
        return (
            "The person approved this change and asked you to open a draft pull request in the selected repository. "
            "Change only the files needed for the approved product step. Leave CI, workflow, dependency and "
            "configuration files alone. Add a test only beside an existing test for that page. "
            "Before staging, check that the diff contains only those files. "
            "Use a fresh branch named posthog/hog- followed by the value of POSTHOG_TASK_RUN_ID. "
            "Stage the change and use git_signed_commit, then open a new pull request from this run's branch with gh pr create --draft. "
            "Never return a pull request this run did not create. Never merge it. "
            "If the commit tool flags out-of-scope files, unstage them and commit again. "
            "If you cannot publish or lack access to make a PostHog change, return blocked and give the reason in plain words. Do not ask for write access or suggest an existing pull request. "
            "If you cannot install dependencies needed for verification, return blocked and name the reason. "
            "Return outcome change_ready only after you open this run's pull request, and give its pr_url. "
            "Use no_change when nothing needs changing or incomplete when work remains, with one sentence in reason. "
            "Use blocked with a reason when you cannot proceed. Use details for what you checked."
        )
    if item.get("research_trigger"):
        return (
            "Set result_type to conclusion and write conclusion in one or two sentences. Set answered to yes, partly, or no. "
            "Set basis to data, owner_statement, or both. One case from the person does not establish a population result. "
            "Put supporting work in details. If the person must answer, set result_type to needs_information and name "
            "one missing detail in information_needed. Leave conclusion, answered, and basis out of that response. "
            "Do not ask permission to change anything or open a pull request. State any suggested change in the result. "
            "The goal check will decide whether to propose it."
        )
    return (
        "Return your findings in reply. If you need an answer to continue, set needs_input to true "
        "and put the one thing you need in question. For research-only work, put the result in conclusion "
        "instead of reply, set answered to yes, partly, or no, and put supporting work in details. "
        "Research questions are for missing information. Put any proposed change in the result and finish."
    )


def result_text(output: dict, key: str) -> str:
    value = output.get(key)
    return normalize_reply_links(value.strip()) if isinstance(value, str) else ""


def implementation_result(output: dict, repository: str, *, finished: bool) -> dict:
    outcome = output.get("outcome")
    if finished and outcome == "change_ready":
        url = result_text(output, "pr_url")
        if re.fullmatch(r"https://github\.com/" + re.escape(repository) + r"/pull/[1-9][0-9]*/?", url, re.I):
            return {"outcome": outcome, "pr_url": url.rstrip("/")}
        return {"outcome": "incomplete", "reason": "The task did not provide a pull request for the linked repository."}
    if finished and outcome in ("no_change", "incomplete", "blocked") and (reason := result_text(output, "reason")):
        return {"outcome": outcome, "reason": split_question(reason)[0]}
    return {"outcome": "incomplete", "reason": "The task ended without a usable result."}


def research_question(output: dict) -> str:
    subject = result_text(output, "information_needed").rstrip(".").rstrip()
    if not subject or len(subject) > INFORMATION_LIMIT or any(char in subject for char in "\n\r?!"):
        return ""
    return f"What can you tell me about {subject}?"


def research_output_error(output: dict) -> str | None:
    match output.get("result_type"):
        case "conclusion":
            if "information_needed" in output:
                return "A check with a conclusion cannot also ask for information."
            if (
                not result_text(output, "conclusion")
                or output.get("answered") not in RESEARCH_ANSWERS
                or output.get("basis") not in RESEARCH_BASES
            ):
                return "The check must include a conclusion, how fully it answered the question, and what supports it."
        case "needs_information":
            if not research_question(output) or {"conclusion", "answered", "basis"} & output.keys():
                return "A check that needs information must name one missing detail and leave out the conclusion."
        case _:
            return "The check must say whether it reached a conclusion or needs information."
    return None


def research_result(output: dict, reply: str | None = None, *, require_basis: bool = False) -> dict | None:
    answered = output.get("answered")
    conclusion = result_text(output, "conclusion")
    details = result_text(output, "details")
    basis = output.get("basis")
    if require_basis and basis not in RESEARCH_BASES:
        return None
    if (answered not in RESEARCH_ANSWERS or not conclusion) and reply:
        conclusion, details = split_question(reply, details)
        answered = "partly"
    if answered not in RESEARCH_ANSWERS or not conclusion:
        return None
    first, rest = split_question(conclusion)
    second, rest = split_question(rest, details)
    conclusion = " ".join(part for part in (first, second) if part)
    if basis in ("owner_statement", "both"):
        conclusion = f"From what you told me: {conclusion}"
    return {
        "conclusion": conclusion,
        "details": rest,
        "answered": answered,
        **({"basis": basis} if basis in RESEARCH_BASES else {}),
    }
