"""Declarative merge-gate policy: loader, resolver, and prompt sanitizer.

The engine's deny/allow/size/tier data lives in the shipped `defaults/policy.yml`,
the repository's own `.stamphog/policy.yml` merged onto it (global, trusted), and
optional per-folder `AGENT_APPROVALS.md` overrides (untrusted, positive
allow-list). This module merges and validates the global policy, resolves the
effective policy for a given set of changed files, and owns the untrusted-text
sanitizer shared with the reviewer prompt.

Security posture (see .stamphog/README.md):
- All files are read from the checked-out working tree - the repo root is
  resolved from this module's own location, never from cwd. In CI the workflow
  checks out `ref: master`, so the working tree IS the trusted ref.
- A malformed global policy hard-fails at load (fail closed - the tool crashes
  rather than approving with a half-loaded policy).
- Folder overrides are a positive allow-list: only explicitly delegated keys
  are read, within contract ceilings. Every AGENT_APPROVALS.md at or above a
  changed file governs it - guidance accumulates and a child file refines its
  ancestors rather than replacing them. An invalid folder file contributes
  nothing itself (frontmatter and prose ignored) but does not cancel its
  ancestors; files with no valid grant on their chain fall to the global pool.
- Folder prose is untrusted advisory text: sanitized and length-capped before
  it reaches the reviewer prompt, where it sits inside the untrusted region.
"""

import os
import re
import functools
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

# ── Untrusted-text sanitizer (shared with reviewer.py) ───────────

# Strip only invisible characters - the prompt-smuggling vectors: C0/C1
# controls, bidi overrides, zero-width chars, and the Unicode tags block
# (invisible ASCII). Visible unicode must survive: reviewer bots express
# verdicts as 👍/👀 in review bodies, and stripping emoji garbles those
# into text that reads like tampering on the next run. ZWJ is stripped
# with the other zero-width chars (it interleaves invisibly into words);
# composite emoji degrade to their visible components, which stays readable.
_INVISIBLE_CHARS_RE = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f"  # C0/C1 controls and DEL (keep \t \n)
    "\u061c"  # Arabic letter mark (bidi)
    "\u200b-\u200f"  # zero-width space/joiners, LRM/RLM
    "\u2028\u2029"  # line/paragraph separators
    "\u202a-\u202e\u2066-\u2069"  # bidi embedding/override/isolate controls
    "\u2060\ufeff"  # word joiner, BOM
    "\U000e0000-\U000e007f]"  # tags block - invisible ASCII smuggling
)


def _sanitize_untrusted(text: str, max_len: int = 200) -> str:
    """Strip invisible/control chars and cap length; visible unicode passes through."""
    return _INVISIBLE_CHARS_RE.sub("", text)[:max_len]


# ── Repo-root resolution ─────────────────────────────────────────


@functools.lru_cache(maxsize=1)
def repo_root() -> Path:
    """Locate the repo root by walking up from this module's own location.

    Deterministic and cwd-independent: the policy files must be read from the
    same checked-out tree as this script, never from wherever the process runs.
    The single resolver for the whole tool; cached, the tree never moves
    mid-process.

    A hosted run names the checkout in STAMPHOG_REPO_ROOT. The checkout is the
    untrusted PR head, so a `.stamphog/` that the PR adds between the checkout
    root and the engine would otherwise become the root.
    """
    explicit_root = os.environ.get("STAMPHOG_REPO_ROOT")
    if explicit_root:
        return Path(explicit_root).resolve()
    here = Path(__file__).resolve().parent
    for parent in [here, *here.parents]:
        if (parent / ".stamphog").is_dir() or (parent / ".git").exists():
            return parent
    raise RuntimeError("Cannot locate repo root (no .stamphog/ or .git found above policy.py)")


def bundled_defaults_dir() -> Path:
    """The shipped defaults beside this module, which the server copies into the sandbox with the engine."""
    return Path(__file__).resolve().parent / "defaults"


def repo_policy_path() -> Path:
    return repo_root() / ".stamphog" / "policy.yml"


def review_guidance_path() -> Path:
    """The repository's own guidance, which replaces the shipped default whole, or the shipped default."""
    repo_guidance = repo_root() / ".stamphog" / "review-guidance.md"
    return repo_guidance if repo_guidance.is_file() else bundled_defaults_dir() / "review-guidance.md"


def steering_path() -> Path:
    return repo_root() / ".stamphog" / "steering.md"


# ── Policy data structures ───────────────────────────────────────


@dataclass(frozen=True)
class DenyCategory:
    description: str
    rationale: str
    # Only the scopes present in the policy file, preserving pattern order.
    # Scope keys are a subset of {"any", "titles", "paths", "edit_paths"}.
    match: dict[str, tuple[str, ...]]
    exempt_author_teams: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class DenyException:
    keyword: str | None
    path_prefixes: tuple[str, ...]
    extensions: tuple[str, ...]


@dataclass(frozen=True)
class SizeGate:
    max_lines: int
    max_files: int


@dataclass(frozen=True)
class T1Subclass:
    max_lines: int
    max_files: int
    # "single-area" (exact match) or "not-cross-cutting" (anything but cross-cutting).
    breadth: str


@dataclass(frozen=True)
class OverrideContract:
    ceiling: int


@dataclass(frozen=True)
class FamiliarityStrong:
    # STRONG = blame overlap ≥ threshold. Deliberately the only criterion: the
    # Jul 2026 backtest found blame overlap the sole monotonic predictor of
    # human rubber-stamps; composite path/recency rules measured nothing.
    min_blame_overlap_pct: float


# Below this many modified lines, blame overlap is too thin to count as assurance for the change.
FAMILIARITY_MIN_MODIFIED_LINES = 10


@dataclass(frozen=True)
class FamiliarityModerate:
    # MODERATE = both satisfied.
    min_prior_prs: int
    max_days_since_touch: int


@dataclass(frozen=True)
class FamiliarityPolicy:
    """Band thresholds for the author-familiarity signal (judgment layer only).

    Non-delegable by construction - absent from the `overrides` contract, so a
    folder file can never grant or tune it.
    """

    strong: FamiliarityStrong
    moderate: FamiliarityModerate


@dataclass(frozen=True)
class OwnershipSource:
    """One ownership-context source: a format plus exactly one locator.

    `format` names an entry in gates.OWNERSHIP_FORMATS; exactly one of `path`
    (a single file) or `glob` (a repo-root glob) is set, dictated by that
    entry's declared locator. Both locators stay repo-relative - the loader
    rejects absolute paths and any `..` escape.
    """

    format: str
    path: str | None = None
    glob: str | None = None


@dataclass(frozen=True, kw_only=True)
class Attestation:
    """A CI check that may lift deny categories for the files it vouches for.

    `check` names the check run, and exactly one of two keys says who may publish its result.
    `app_id` pins the check run to its publisher App, because any workflow can post a check run under
    any name as github-actions. `workflow` instead names a default-branch workflow file, with the
    `job` that publishes and the `events` it may run on. That job signs its check run with a GitHub
    Actions OIDC token, and the server passes a result whose token, job and code it verified to the
    engine (`WORKFLOW_PROOF_KEY`, see the backend's `workflow_proofs.py`). `lifts` names the deny
    categories the check may lift. It may be empty only on an entry that pins its publisher, whose
    proof then only covers an admitted bot's files. `paths` names the files it may lift them for, and `sibling_files` the
    companion filenames that are lifted with a file beside them. `title`, when set, is a pattern for the PR titles the publisher
    posts a result for. A PR whose title does not match never waits for the check, because none is
    coming.

    `publisher_files` and `issuer` both name the default-branch paths the publisher runs from, and an
    entry declares at most one of them. `publisher_files` lists the paths in the policy. `issuer`
    names the publisher's own manifest (see `parse_issuer_manifest`), and the loader reads its
    `paths` from the default-branch copy into `issuer_paths`, empty when the manifest is missing or
    invalid. A result of such an entry counts only when it pins every one of those paths, and only
    while the default branch still holds every object the result pins.
    """

    name: str
    check: str
    lifts: tuple[str, ...]
    paths: tuple[str, ...]
    sibling_files: tuple[str, ...] = ()
    publisher_files: tuple[str, ...] = ()
    issuer: str = ""
    issuer_paths: tuple[str, ...] = ()
    title: str = ""
    app_id: int | None = None
    workflow: str = ""
    job: str = ""
    events: tuple[str, ...] = ()

    @property
    def pins_publisher(self) -> bool:
        """True when a result must pin the default-branch paths its publisher runs from.

        Only such a result names the PR and head it proved, and comes from a publisher the default
        branch pins, so only such an entry counts for an admitted bot.
        """
        return bool(self.publisher_files or self.issuer)

    @property
    def required_pins(self) -> tuple[str, ...]:
        """The keys a result's `blobs` must hold, empty for an issuer entry whose manifest is unusable."""
        return self.publisher_files or self.issuer_paths

    @property
    def usable(self) -> bool:
        """False for an issuer entry whose manifest is missing or invalid. Such an entry lifts nothing."""
        return not self.pins_publisher or bool(self.required_pins)


@dataclass(frozen=True, kw_only=True)
class BotAuthor:
    """A bot whose PRs the hosted server may admit to review.

    `login` and `id` together name one GitHub account, because a login can be renamed and claimed
    by someone else while the numeric id cannot. `attestations` names the entries whose proofs count
    for this bot. Empty means every entry that pins its publisher. A bot whose credential other
    workflows can reach must name only the lanes that check its own output, because an any-author
    lane such as a revert proof would otherwise vouch for whatever that credential opens.
    """

    name: str
    login: str
    id: int
    attestations: tuple[str, ...] = ()


@dataclass(frozen=True)
class Policy:
    version: int
    deny: dict[str, DenyCategory]
    allow_path_patterns: tuple[str, ...]
    allow_extensions: frozenset[str]
    size_gate: SizeGate
    t1_subclasses: dict[str, T1Subclass]
    overrides: dict[str, OverrideContract]
    familiarity: FamiliarityPolicy
    ownership: tuple[OwnershipSource, ...]
    deny_exceptions: dict[str, tuple[DenyException, ...]] = field(default_factory=dict)
    attestations: tuple[Attestation, ...] = ()
    bot_authors: tuple[BotAuthor, ...] = ()

    def deny_pattern_defs(self) -> dict[str, dict[str, list[str]]]:
        """Reconstruct the raw scope→patterns mapping the compiler consumes."""
        return {
            category: {scope: list(pats) for scope, pats in cat.match.items()} for category, cat in self.deny.items()
        }


@dataclass(frozen=True)
class ScopeBudget:
    """One size-gate ceiling and the files it governs.

    `path` is the nearest AGENT_APPROVALS.md granting that ceiling (repo-relative);
    None is the global pool, which absorbs every file whose chain grants that
    ceiling nowhere, so splitting files across pseudo-scopes can never inflate
    the allowance.
    """

    path: str | None
    ceiling: int
    files: tuple[str, ...]


@dataclass(frozen=True)
class EffectivePolicy:
    """Per-PR resolved policy: per-scope size budgets plus advisory prose.

    Mixed PRs get mixed leniency: every AGENT_APPROVALS.md at or above a changed
    file governs it, and each ceiling resolves on its own - a file is budgeted by
    the nearest folder on its chain granting that ceiling, and by the global pool
    when no folder on the chain grants it. Lines and files therefore partition
    independently, so a folder that raises one ceiling never opens a second
    budget for the other. No file ever gets more leniency than its own chain
    grants.

    Per-scope budgets alone would let a PR's total grow with the number of
    scopes it touches, so each ceiling also carries a roof over the whole PR.
    """

    file_scopes: tuple[ScopeBudget, ...]
    line_scopes: tuple[ScopeBudget, ...]
    folder_prose: str | None = None
    invalid_folder_files: tuple[str, ...] = ()

    @property
    def line_roof(self) -> int:
        """Whole-PR substantive line ceiling: the most generous one in play.

        Every grant is validated at or under the delegation ceiling, the global
        pool is always a scope, and the loader rejects a ceiling under its own
        global default, so the roof stays between the global default and that
        ceiling. With no grant in play it equals the global default, which is
        the single global total the gate had before ceilings became delegable.
        """
        return max(scope.ceiling for scope in self.line_scopes)

    @property
    def file_roof(self) -> int:
        """Whole-PR substantive file ceiling. See `line_roof`."""
        return max(scope.ceiling for scope in self.file_scopes)

    def governed_file_counts(self) -> tuple[tuple[str, int], ...]:
        """Changed files each granting AGENT_APPROVALS.md governs, path-sorted.

        A folder can govern a file's line ceiling, its file ceiling, or both, so
        each file counts once per folder.
        """
        governed: dict[str, set[str]] = {}
        for scope in (*self.file_scopes, *self.line_scopes):
            if scope.path is not None:
                governed.setdefault(scope.path, set()).update(scope.files)
        return tuple((path, len(files)) for path, files in sorted(governed.items()))


class PolicyError(ValueError):
    """Raised when the global policy is malformed - fail closed at load time."""


# ── Global policy loading + validation ───────────────────────────

_TOP_LEVEL_KEYS = {"version", "deny", "allow", "size_gate", "tiers", "overrides", "familiarity", "ownership"}
# Keys that the hosted server owns and parses itself, and that the engine does not. The top level
# allows them, so a repo that declares one does not hard-fail every review. They are never required,
# and the engine never reads their contents. `digest` is read by logic/digest_config.py. `dismiss`
# is tolerated for policies that still declare it, and nothing reads it: the server decides whether
# a push may retain a standing approval (logic/approval_retention.py). A repo that could widen those
# rules could keep an approval standing across arbitrary code pushes.
_SERVER_ONLY_TOP_LEVEL_KEYS = {"digest", "dismiss"}
_OPTIONAL_TOP_LEVEL_KEYS = {"deny_exceptions", "attestations", "bot_authors"}
# GitHub Actions. Any workflow's GITHUB_TOKEN posts check runs as this App, so a result from it
# proves nothing about who produced it.
_GITHUB_ACTIONS_APP_ID = 15368
_ATTESTATION_REQUIRED_KEYS = {"name", "check", "lifts", "paths"}
_ATTESTATION_KEYS = _ATTESTATION_REQUIRED_KEYS | {
    "app_id",
    "workflow",
    "job",
    "events",
    "sibling_files",
    "publisher_files",
    "issuer",
    "title",
}
# A workflow publisher counts only on events whose workflow file GitHub always reads from the default
# branch, which includes a `pull_request_target` run for a PR into any other branch. A `pull_request`
# run uses the workflow the PR's merge holds, and `push` and `workflow_dispatch` run whatever any
# writer pushed or chose, so none of them proves which code ran.
WORKFLOW_PUBLISHER_EVENTS = ("workflow_run", "pull_request_target")
_WORKFLOW_PATH_RE = re.compile(r"\.github/workflows/[A-Za-z0-9._-]+\.ya?ml")
# Limits for an issuer manifest, the same ones the publisher's own parser holds it to.
ISSUER_MANIFEST_MAX_BYTES = 16 * 1024
ISSUER_MANIFEST_MAX_PATHS = 32
# An issuer path holds letters, digits, `.`, `_`, `-` and `/` only, so no `%` escape can decode to `..`.
_ISSUER_PATH_RE = re.compile(r"[A-Za-z0-9._/-]+")
_GLOB_CHARACTERS_RE = re.compile(r"[*?\[\]{}\\]")
_BOT_AUTHOR_KEYS = {"name", "login", "id"}
_OPTIONAL_BOT_AUTHOR_KEYS = {"attestations"}
_DENY_SCOPES = {"any", "titles", "paths", "edit_paths"}
_BREADTH_RULES = {"single-area", "not-cross-cutting"}

# The delegation contract's delegable keys. Everything else (deny, allow, tiers)
# is non-delegable by construction.
_DELEGABLE_KEYS = {"size_gate.max_files", "size_gate.max_lines"}
_SIZE_GATE_DELEGATIONS = {"max_files": "size_gate.max_files", "max_lines": "size_gate.max_lines"}

# Invariant 7: self-governance deny must cover these path families so a future
# policy edit cannot silently drop stamphog's protection of its own files.
# The engine token is location-agnostic on purpose: this repo keeps the engine under the stamphog
# product while vendored copies keep it under tools/, and both must stay self-governed.
_SELF_GOVERNANCE_REQUIRED = (".stamphog/", "AGENT_APPROVALS", "pr-approval-agent/")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise PolicyError(message)


def _compile_or_raise(pattern: str, context: str) -> None:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise PolicyError(f"{context}: pattern {pattern!r} does not compile: {exc}") from exc


_TEAM_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_DENY_EXCEPTION_KEYS = {"keyword", "path_prefixes", "extensions"}
_LITERAL_KEYWORD_RE = re.compile(r"[A-Za-z0-9_-]+")
_DENY_EXCEPTION_METACHARS_RE = re.compile(r"[\\*?\[\]{}()+|^$\x00-\x1f\x7f-\x9f]")


def _parse_exempt_author_teams(category: str, raw: Any) -> tuple[str, ...]:
    context = f"deny.{category}.exempt_author_teams"
    _require(isinstance(raw, list), f"{context}: must be a list")
    # A team that may approve edits to the policy could widen its own exemption.
    _require(not (raw and category == "stamphog_policy"), f"{context}: the self-governance category exempts nobody")
    for team in raw:
        # Membership is matched against bare slugs, so `@PostHog/team-x` would exempt nobody without an error.
        _require(
            isinstance(team, str) and bool(_TEAM_SLUG_RE.match(team)),
            f"{context}: {team!r} is not a bare GitHub team slug like 'team-workflows'",
        )
    return tuple(raw)


def _parse_deny(raw: Any, lockfile_names: Iterable[str]) -> dict[str, DenyCategory]:
    _require(isinstance(raw, dict) and bool(raw), "deny: must be a non-empty mapping")
    lockfile_patterns = [re.escape(name) for name in sorted(lockfile_names)]

    deny: dict[str, DenyCategory] = {}
    for category, spec in raw.items():
        _require(isinstance(spec, dict), f"deny.{category}: must be a mapping")
        match_raw = spec.get("match")
        _require(isinstance(match_raw, dict) and bool(match_raw), f"deny.{category}.match: must be a non-empty mapping")

        match: dict[str, tuple[str, ...]] = {}
        for scope, patterns in match_raw.items():
            _require(scope in _DENY_SCOPES, f"deny.{category}.match.{scope}: unknown scope")
            _require(
                isinstance(patterns, list) and bool(patterns),
                f"deny.{category}.match.{scope}: must be a non-empty list",
            )
            values = list(patterns)
            # Splice the code-derived lockfile names ahead of the literal
            # patterns - they stay code-sourced (see DEPENDENCY_ECOSYSTEMS).
            if category == "deps_toolchain" and scope == "paths":
                values = lockfile_patterns + values
            for pattern in values:
                _require(isinstance(pattern, str), f"deny.{category}.match.{scope}: patterns must be strings")
                _compile_or_raise(pattern, f"deny.{category}.match.{scope}")
            match[scope] = tuple(values)

        _require(
            "exempt_path_prefixes" not in spec,
            f"deny.{category}.exempt_path_prefixes: removed, declare deny_exceptions.{category} with path_prefixes instead",
        )
        deny[category] = DenyCategory(
            description=str(spec.get("description", "")),
            rationale=str(spec.get("rationale", "")),
            match=match,
            exempt_author_teams=_parse_exempt_author_teams(category, spec.get("exempt_author_teams", [])),
        )

    _assert_self_governance(deny)
    if lockfile_patterns:
        # Same fail-closed posture as self-governance: renaming or splitting
        # the category must break loudly, not silently drop lockfile coverage.
        _require(
            "deps_toolchain" in deny,
            "deny: missing 'deps_toolchain' category (the code-derived lockfile patterns splice into it)",
        )
    return deny


def _require_workflow_publisher(entry: Mapping[str, Any], context: str) -> None:
    workflow = entry["workflow"]
    _require(
        isinstance(workflow, str) and _WORKFLOW_PATH_RE.fullmatch(workflow) is not None,
        f"{context}.workflow: must be a file directly under .github/workflows/",
    )
    job = entry.get("job")
    _require(isinstance(job, str) and bool(job), f"{context}.job: must name the publishing job")
    for event in _parse_string_list(entry.get("events"), f"{context}.events", non_empty=True):
        _require(
            event in WORKFLOW_PUBLISHER_EVENTS,
            f"{context}.events: {event!r} does not run the default branch's workflow; use {list(WORKFLOW_PUBLISHER_EVENTS)}",
        )


def compile_deny_pattern(p: str, *, for_paths: bool) -> re.Pattern[str]:
    r"""Compile a single deny pattern into a case-insensitive regex.

    Patterns containing path separators (/) or starting with a dot are
    treated as literal path fragments — no boundaries added.

    For other patterns, boundary matching depends on context:
    - Title matching uses \b (standard word boundaries — underscore is
      a word char, which is correct for natural-language titles).
    - Path matching uses a looser boundary that also breaks on _ and -,
      since file paths use those as separators. This ensures "secret"
      matches "secret_key_store.py" but not "nosecrets.py".
    """
    if "/" in p or p.startswith(r"\."):
        return re.compile(rf"(?i){p}")
    if for_paths:
        # Break on non-alphanumeric (including _ and -) or string edges
        return re.compile(rf"(?i)(?<![a-zA-Z0-9]){p}(?![a-zA-Z0-9])")
    return re.compile(rf"(?i)\b{p}\b")


def _self_governed(path: str, deny: Mapping[str, DenyCategory]) -> bool:
    """True when a `stamphog_policy` path pattern denies every edit to `path`, the way the gate matches it.

    `edit_paths` patterns do not count, because an edit that only adds lines passes them.
    """
    scopes = deny["stamphog_policy"].match
    patterns = scopes.get("paths", ()) + scopes.get("any", ())
    return any(compile_deny_pattern(pattern, for_paths=True).search(path.lower()) for pattern in patterns)


def _parse_attestations(raw: Any, deny: Mapping[str, DenyCategory]) -> tuple[Attestation, ...]:
    _require(isinstance(raw, list), "attestations: must be a list")
    attestations: list[Attestation] = []
    for index, entry in enumerate(raw):
        context = f"attestations[{index}]"
        _require(isinstance(entry, dict), f"{context}: must be a mapping")
        unknown = set(entry) - _ATTESTATION_KEYS
        _require(not unknown, f"{context}: unknown keys {sorted(unknown)}")
        missing = _ATTESTATION_REQUIRED_KEYS - set(entry)
        _require(not missing, f"{context}: missing keys {sorted(missing)}")
        name = entry["name"]
        _require(isinstance(name, str) and bool(name), f"{context}.name: must be a non-empty string")
        _require(name not in {a.name for a in attestations}, f"{context}.name: duplicate {name!r}")
        _require(
            isinstance(entry["check"], str) and bool(entry["check"]), f"{context}.check: must be a non-empty string"
        )
        _require(
            ("app_id" in entry) != ("workflow" in entry), f"{context}: declares exactly one of app_id and workflow"
        )
        app_id = None
        workflow, job, events = "", "", ()
        if "app_id" in entry:
            _require(not ("job" in entry or "events" in entry), f"{context}: job and events go with workflow")
            app_id = _require_positive_int(entry["app_id"], f"{context}.app_id")
            _require(
                app_id != _GITHUB_ACTIONS_APP_ID,
                f"{context}.app_id: github-actions cannot attest, pin the publisher App",
            )
        else:
            _require_workflow_publisher(entry, context)
            workflow, job, events = entry["workflow"], entry["job"], tuple(entry["events"])
        pins_publisher = "issuer" in entry or bool(entry.get("publisher_files"))
        lifts = _parse_string_list(entry["lifts"], f"{context}.lifts", non_empty=not pins_publisher)
        for category in lifts:
            _require(category in deny, f"{context}.lifts: unknown deny category {category!r}")
            _require(category != "stamphog_policy", f"{context}.lifts: stamphog_policy cannot be lifted")
        paths = _parse_string_list(entry["paths"], f"{context}.paths", non_empty=True)
        for pattern in paths:
            _compile_or_raise(pattern, f"{context}.paths")
        siblings = _parse_string_list(entry.get("sibling_files", []), f"{context}.sibling_files")
        for sibling in siblings:
            _require("/" not in sibling, f"{context}.sibling_files: {sibling!r} must be a bare filename")
        publisher_files = _parse_string_list(entry.get("publisher_files", []), f"{context}.publisher_files")
        for path in publisher_files:
            _require_repo_relative(path, f"{context}.publisher_files")
        # Each key names where the pinned paths come from, so an entry with both has no single answer.
        _require(
            not ("issuer" in entry and "publisher_files" in entry),
            f"{context}: declares both issuer and publisher_files",
        )
        issuer = entry.get("issuer", "")
        if "issuer" in entry:
            _require(
                isinstance(issuer, str) and is_issuer_path(issuer),
                f"{context}.issuer: must be a plain .yml or .yaml path outside the engine directories",
            )
            # The manifest decides what a proof must pin, as a `publisher_files` list in the policy
            # does, so an edit to it needs the same human review as an edit to the policy.
            _require(
                _self_governed(issuer, deny),
                f"{context}.issuer: {issuer!r} must match a deny.stamphog_policy path pattern",
            )
        title = entry.get("title", "")
        if "title" in entry:
            _require(isinstance(title, str) and bool(title), f"{context}.title: must be a non-empty string")
            _compile_or_raise(title, f"{context}.title")
        attestations.append(
            Attestation(
                name=name,
                check=entry["check"],
                app_id=app_id,
                workflow=workflow,
                job=job,
                events=events,
                lifts=lifts,
                paths=paths,
                sibling_files=siblings,
                publisher_files=publisher_files,
                issuer=issuer,
                title=title,
            )
        )
    return tuple(attestations)


def is_plain_repo_path(path: str) -> bool:
    """A repo-relative path with no glob, no `.` or `..` segment, and no empty segment.

    A trailing `/` marks a directory.
    """
    if not path or _GLOB_CHARACTERS_RE.search(path):
        return False
    return all(segment not in ("", ".", "..") for segment in path.removesuffix("/").split("/"))


def is_issuer_path(path: str) -> bool:
    """A plain repo-relative YAML file outside the directories the engine and its owners package run from.

    The server writes the manifest into the tree the engine runs from, at this path. A `.py` file
    there, or any file beside those modules, would run as code when the engine imports its modules.
    The server's `issuer_manifests.py` holds the path to the same rule.
    """
    if not _ISSUER_PATH_RE.fullmatch(path) or not is_plain_repo_path(path) or not path.endswith((".yml", ".yaml")):
        return False
    return not path.startswith(("tools/pr-approval-agent/", "tools/owners/"))


def parse_issuer_manifest(text: str, own_path: str) -> tuple[str, ...]:
    """The `paths` of an issuer manifest, the default-branch paths its publisher runs from.

    The publisher owns this file and the policy only names it, so the list lives in one place. A
    path that ends in `/` is a directory, which a result pins by its git tree id, and any other
    path is a file pinned by its blob id. The manifest must cover itself, because it decides what
    is pinned, so an edit to it must change a pin as well. Raises PolicyError on anything else.
    """
    _require(
        len(text.encode()) <= ISSUER_MANIFEST_MAX_BYTES,
        f"{own_path}: larger than {ISSUER_MANIFEST_MAX_BYTES} bytes",
    )
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyError(f"{own_path}: does not parse: {exc}") from exc
    _require(isinstance(loaded, dict) and set(loaded) == {"paths"}, f"{own_path}: must hold the single key `paths`")
    raw = loaded["paths"]
    _require(isinstance(raw, list) and bool(raw), f"{own_path}: `paths` must be a non-empty list")
    _require(len(raw) <= ISSUER_MANIFEST_MAX_PATHS, f"{own_path}: lists more than {ISSUER_MANIFEST_MAX_PATHS} paths")
    for path in raw:
        _require(isinstance(path, str) and is_plain_repo_path(path), f"{own_path}: {path!r} is not a plain path")
    _require(len(set(raw)) == len(raw), f"{own_path}: lists a path twice")
    _require(
        any(entry == own_path or (entry.endswith("/") and own_path.startswith(entry)) for entry in raw),
        f"{own_path}: does not cover itself",
    )
    return tuple(raw)


def _read_issuer_paths(root: Path, issuer: str) -> tuple[str, ...]:
    """The manifest's paths, or empty when it is missing or invalid, which makes the entry unusable."""
    try:
        return parse_issuer_manifest((root / issuer).read_text(), issuer)
    except (OSError, UnicodeDecodeError, PolicyError):
        return ()


def with_issuer_paths(policy: Policy, root: Path) -> Policy:
    """The policy with each issuer entry's paths read from its manifest under `root`."""
    attestations = tuple(
        replace(attestation, issuer_paths=_read_issuer_paths(root, attestation.issuer))
        if attestation.issuer
        else attestation
        for attestation in policy.attestations
    )
    return replace(policy, attestations=attestations)


def _parse_bot_authors(raw: Any, attestations: tuple[Attestation, ...]) -> tuple[BotAuthor, ...]:
    _require(isinstance(raw, list), "bot_authors: must be a list")
    bot_authors: list[BotAuthor] = []
    for index, entry in enumerate(raw):
        context = f"bot_authors[{index}]"
        _require(isinstance(entry, dict), f"{context}: must be a mapping")
        _require(
            _BOT_AUTHOR_KEYS <= set(entry) <= _BOT_AUTHOR_KEYS | _OPTIONAL_BOT_AUTHOR_KEYS,
            f"{context}: keys must be {sorted(_BOT_AUTHOR_KEYS)} and optionally {sorted(_OPTIONAL_BOT_AUTHOR_KEYS)}",
        )
        name, login = entry["name"], entry["login"]
        _require(isinstance(name, str) and bool(name), f"{context}.name: must be a non-empty string")
        _require(name not in {b.name for b in bot_authors}, f"{context}.name: duplicate {name!r}")
        # GitHub appends [bot] to every App's login, so a bare login names a person or a machine user.
        _require(isinstance(login, str) and login.endswith("[bot]"), f"{context}.login: must end with [bot]")
        _require(login not in {b.login for b in bot_authors}, f"{context}.login: duplicate {login!r}")
        pinned = {attestation.name for attestation in attestations if attestation.pins_publisher}
        allowed = (
            _parse_string_list(entry["attestations"], f"{context}.attestations", non_empty=True)
            if "attestations" in entry
            else ()
        )
        for attestation_name in allowed:
            _require(
                attestation_name in pinned,
                f"{context}.attestations: {attestation_name!r} is not an attestation that pins its publisher",
            )
        user_id = _require_positive_int(entry["id"], f"{context}.id")
        bot_authors.append(BotAuthor(name=name, login=login, id=user_id, attestations=allowed))
    return tuple(bot_authors)


def _parse_string_list(raw: object, context: str, *, non_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise PolicyError(f"{context}: must be a list")
    _require(not non_empty or bool(raw), f"{context}: must be a non-empty list")
    _require(all(isinstance(v, str) and bool(v) for v in raw), f"{context}: entries must be non-empty strings")
    return tuple(raw)


def _parse_deny_exception_prefixes(raw: object, context: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise PolicyError(f"{context}: must be a non-empty list")
    prefixes: list[str] = []
    for prefix in raw:
        if not isinstance(prefix, str):
            raise PolicyError(f"{context}: prefixes must be strings")
        _require(
            prefix.endswith("/")
            and all(segment not in {"", ".", ".."} for segment in prefix[:-1].split("/"))
            and not any(character.isspace() for character in prefix)
            and not _DENY_EXCEPTION_METACHARS_RE.search(prefix),
            f"{context}: {prefix!r} must be a literal relative POSIX directory prefix with a trailing slash",
        )
        prefixes.append(prefix.lower())
    return tuple(prefixes)


def _parse_deny_exception_extensions(raw: object, context: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise PolicyError(f"{context}: must be a non-empty list")
    extensions: list[str] = []
    for extension in raw:
        if not isinstance(extension, str):
            raise PolicyError(f"{context}: extensions must be strings")
        _require(
            extension.startswith(".")
            and all(extension[1:].split("."))
            and "/" not in extension
            and not any(character.isspace() for character in extension)
            and not _DENY_EXCEPTION_METACHARS_RE.search(extension),
            f"{context}: {extension!r} must be a literal dot-prefixed suffix",
        )
        extensions.append(extension.lower())
    return tuple(extensions)


def _parse_deny_exceptions(raw: object, deny: dict[str, DenyCategory]) -> dict[str, tuple[DenyException, ...]]:
    if not isinstance(raw, dict):
        raise PolicyError("deny_exceptions: must be a mapping")
    exceptions: dict[str, tuple[DenyException, ...]] = {}
    for category, rules in raw.items():
        context = f"deny_exceptions.{category}"
        if not isinstance(category, str) or category not in deny:
            raise PolicyError(f"{context}: unknown deny category")
        _require(category != "stamphog_policy", f"{context}: the self-governance category exempts nobody")
        if not isinstance(rules, list) or not rules:
            raise PolicyError(f"{context}: must be a non-empty list")
        parsed: list[DenyException] = []
        for index, rule in enumerate(rules):
            rule_context = f"{context}[{index}]"
            if not isinstance(rule, dict):
                raise PolicyError(f"{rule_context}: must be a mapping")
            unknown = set(rule) - _DENY_EXCEPTION_KEYS
            _require(not unknown, f"{rule_context}: unknown keys {sorted(unknown, key=str)}")
            prefixes = _parse_deny_exception_prefixes(rule.get("path_prefixes"), f"{rule_context}.path_prefixes")
            extensions = (
                _parse_deny_exception_extensions(rule["extensions"], f"{rule_context}.extensions")
                if "extensions" in rule
                else ()
            )
            keyword = None
            if "keyword" in rule:
                requested = rule["keyword"]
                if not isinstance(requested, str) or not _LITERAL_KEYWORD_RE.fullmatch(requested):
                    raise PolicyError(f"{rule_context}.keyword: must be a non-empty literal ASCII token")
                keyword = next(
                    (
                        pattern
                        for scope in ("any", "paths", "edit_paths")
                        for pattern in deny[category].match.get(scope, ())
                        if _LITERAL_KEYWORD_RE.fullmatch(pattern) and pattern.lower() == requested.lower()
                    ),
                    None,
                )
                _require(
                    keyword is not None,
                    f"{rule_context}.keyword: {requested!r} is not a path-capable literal pattern in this deny category",
                )
            parsed.append(DenyException(keyword=keyword, path_prefixes=prefixes, extensions=extensions))
        exceptions[category] = tuple(parsed)
    return exceptions


def _assert_self_governance(deny: dict[str, DenyCategory]) -> None:
    _require("stamphog_policy" in deny, "deny: missing required 'stamphog_policy' self-governance category")
    paths = " ".join(deny["stamphog_policy"].match.get("paths", ()))
    for token in _SELF_GOVERNANCE_REQUIRED:
        _require(token in paths, f"deny.stamphog_policy: self-governance must cover {token!r}")


def _parse_allow(raw: Any) -> tuple[tuple[str, ...], frozenset[str]]:
    _require(isinstance(raw, dict), "allow: must be a mapping")
    path_patterns = raw.get("path_patterns")
    extensions = raw.get("extensions_only")
    _require(isinstance(path_patterns, list) and bool(path_patterns), "allow.path_patterns: must be a non-empty list")
    _require(isinstance(extensions, list) and bool(extensions), "allow.extensions_only: must be a non-empty list")
    return tuple(str(p) for p in path_patterns), frozenset(str(e) for e in extensions)


def _parse_size_gate(raw: Any) -> SizeGate:
    _require(isinstance(raw, dict), "size_gate: must be a mapping")
    max_lines = raw.get("max_lines")
    max_files = raw.get("max_files")
    _require(isinstance(max_lines, int) and not isinstance(max_lines, bool), "size_gate.max_lines: must be an integer")
    _require(isinstance(max_files, int) and not isinstance(max_files, bool), "size_gate.max_files: must be an integer")
    return SizeGate(max_lines=max_lines, max_files=max_files)


def _parse_tiers(raw: Any) -> dict[str, T1Subclass]:
    _require(isinstance(raw, dict), "tiers: must be a mapping")
    subclasses_raw = raw.get("t1_subclasses")
    _require(
        isinstance(subclasses_raw, dict) and bool(subclasses_raw),
        "tiers.t1_subclasses: must be a non-empty mapping",
    )
    subclasses: dict[str, T1Subclass] = {}
    for name, spec in subclasses_raw.items():
        _require(isinstance(spec, dict), f"tiers.t1_subclasses.{name}: must be a mapping")
        max_lines = spec.get("max_lines")
        max_files = spec.get("max_files")
        breadth = spec.get("breadth")
        _require(
            isinstance(max_lines, int) and not isinstance(max_lines, bool), f"{name}.max_lines: must be an integer"
        )
        _require(
            isinstance(max_files, int) and not isinstance(max_files, bool), f"{name}.max_files: must be an integer"
        )
        _require(breadth in _BREADTH_RULES, f"{name}.breadth: must be one of {sorted(_BREADTH_RULES)}")
        subclasses[name] = T1Subclass(max_lines=max_lines, max_files=max_files, breadth=breadth)
    return subclasses


def _parse_overrides(raw: Any) -> dict[str, OverrideContract]:
    _require(isinstance(raw, dict), "overrides: must be a mapping")
    overrides: dict[str, OverrideContract] = {}
    for key, spec in raw.items():
        _require(key in _DELEGABLE_KEYS, f"overrides.{key}: not a delegable key (allowed: {sorted(_DELEGABLE_KEYS)})")
        _require(isinstance(spec, dict), f"overrides.{key}: must be a mapping")
        ceiling = spec.get("ceiling")
        _require(
            isinstance(ceiling, int) and not isinstance(ceiling, bool), f"overrides.{key}.ceiling: must be an integer"
        )
        overrides[key] = OverrideContract(ceiling=ceiling)
    return overrides


def _require_ceilings_cover_globals(size_gate: SizeGate, overrides: dict[str, OverrideContract]) -> None:
    """A delegation ceiling under its own global default is incoherent - fail closed.

    The ceiling is what bounds a PR's whole-PR roof. Under the global default it
    would bound nothing, because the always-present global pool already carries
    the roof past it, and delegation could then only ever lower a folder's
    allowance.
    """
    globals_by_key = {"size_gate.max_lines": size_gate.max_lines, "size_gate.max_files": size_gate.max_files}
    for key, contract in overrides.items():
        global_value = globals_by_key.get(key)
        if global_value is None:
            continue
        _require(
            contract.ceiling >= global_value,
            f"overrides.{key}.ceiling: {contract.ceiling} is under the global {key} ({global_value})",
        )


_FAMILIARITY_STRONG_KEYS = {"min_blame_overlap_pct"}
_FAMILIARITY_MODERATE_KEYS = {"min_prior_prs", "max_days_since_touch"}


def _require_percentage(value: Any, context: str) -> float:
    _require(isinstance(value, (int, float)) and not isinstance(value, bool), f"{context}: must be a number")
    _require(0 <= value <= 100, f"{context}: must be between 0 and 100")
    return float(value)


def _require_positive_int(value: Any, context: str) -> int:
    _require(isinstance(value, int) and not isinstance(value, bool), f"{context}: must be an integer")
    _require(value > 0, f"{context}: must be positive")
    return value


def _require_exact_keys(raw: dict, expected: set[str], context: str) -> None:
    unknown = set(raw) - expected
    _require(not unknown, f"{context}: unknown keys {sorted(unknown)}")
    missing = expected - set(raw)
    _require(not missing, f"{context}: missing keys {sorted(missing)}")


def _parse_familiarity(raw: Any) -> FamiliarityPolicy:
    _require(isinstance(raw, dict), "familiarity: must be a mapping")
    _require_exact_keys(raw, {"strong", "moderate"}, "familiarity")

    strong_raw = raw["strong"]
    moderate_raw = raw["moderate"]
    _require(isinstance(strong_raw, dict), "familiarity.strong: must be a mapping")
    _require(isinstance(moderate_raw, dict), "familiarity.moderate: must be a mapping")
    _require_exact_keys(strong_raw, _FAMILIARITY_STRONG_KEYS, "familiarity.strong")
    _require_exact_keys(moderate_raw, _FAMILIARITY_MODERATE_KEYS, "familiarity.moderate")

    strong = FamiliarityStrong(
        min_blame_overlap_pct=_require_percentage(
            strong_raw["min_blame_overlap_pct"], "familiarity.strong.min_blame_overlap_pct"
        ),
    )
    moderate = FamiliarityModerate(
        min_prior_prs=_require_positive_int(moderate_raw["min_prior_prs"], "familiarity.moderate.min_prior_prs"),
        max_days_since_touch=_require_positive_int(
            moderate_raw["max_days_since_touch"], "familiarity.moderate.max_days_since_touch"
        ),
    )
    return FamiliarityPolicy(strong=strong, moderate=moderate)


def _require_repo_relative(value: str, context: str) -> None:
    """A source locator must stay inside the checked-out tree - no absolute path, no `..`.

    The workflow pins `ref: master`, so sources are read from the trusted
    checkout; an absolute or escaping locator could reach outside it.
    """
    parts = PurePosixPath(value).parts
    _require(not PurePosixPath(value).is_absolute(), f"{context}: must be repo-relative, not absolute")
    _require(".." not in parts, f"{context}: must not escape the repo (no '..')")


def _parse_ownership(raw: Any, known_formats: Mapping[str, str]) -> tuple[OwnershipSource, ...]:
    _require(isinstance(raw, dict), "ownership: must be a mapping")
    _require_exact_keys(raw, {"sources"}, "ownership")
    sources_raw = raw["sources"]
    _require(isinstance(sources_raw, list) and bool(sources_raw), "ownership.sources: must be a non-empty list")

    formats = dict(known_formats)
    sources: list[OwnershipSource] = []
    for index, entry in enumerate(sources_raw):
        context = f"ownership.sources[{index}]"
        _require(isinstance(entry, dict), f"{context}: must be a mapping")
        _require(
            not set(entry) - {"format", "path", "glob"},
            f"{context}: unknown keys {sorted(set(entry) - {'format', 'path', 'glob'})}",
        )

        fmt = entry.get("format")
        _require(isinstance(fmt, str) and fmt in formats, f"{context}.format: must be one of {sorted(formats)}")

        key = formats[fmt]
        locator_keys = {"path", "glob"} & set(entry)
        _require(locator_keys == {key}, f"{context}: format {fmt!r} takes exactly one locator, {key!r}")
        value = entry[key]
        _require(isinstance(value, str) and bool(value), f"{context}.{key}: must be a non-empty string")
        _require_repo_relative(value, f"{context}.{key}")
        sources.append(OwnershipSource(format=fmt, **{key: value}))
    return tuple(sources)


_EXTEND_PREFIX = "extend_"


def _merge_mapping(base: Mapping[str, Any], overlay: Mapping[str, Any], context: str) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        key_context = f"{context}{key}"
        if isinstance(key, str) and key.startswith(_EXTEND_PREFIX):
            target = key.removeprefix(_EXTEND_PREFIX)
            _require(target not in overlay, f"{key_context}: cannot both replace and extend {context}{target}")
            inherited = base.get(target)
            _require(isinstance(inherited, list), f"{key_context}: no inherited list {context}{target} to extend")
            _require(isinstance(value, list), f"{key_context}: must be a list")
            merged[target] = inherited + [item for item in value if item not in inherited]
        elif isinstance(value, dict) and isinstance(base.get(key), dict):
            merged[key] = _merge_mapping(base[key], value, f"{key_context}.")
        else:
            merged[key] = value
    return merged


def merge_policy(default: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """A repository's policy.yml merged onto the shipped default.

    Mappings merge key by key, so a repository declares only what it changes: one deny category,
    one field of a category, one threshold. A list the repository declares replaces the default's
    list, and an `extend_<name>` key appends to the default's `<name>` list instead. Lists never
    merge silently, because a repository could then not drop an inherited entry.
    """
    _require(isinstance(overlay, dict), "policy root: must be a mapping")
    return _merge_mapping(default, overlay, "")


def _assert_self_governance_floor(default: dict[str, Any], merged: dict[str, Any]) -> None:
    """A repository may extend the self-governance deny, but never drop a shipped pattern from it."""
    shipped = default["deny"]["stamphog_policy"]["match"]["paths"]
    effective = ((merged.get("deny") or {}).get("stamphog_policy") or {}).get("match") or {}
    missing = [pattern for pattern in shipped if pattern not in (effective.get("paths") or [])]
    _require(not missing, f"deny.stamphog_policy.match.paths: drops the shipped self-governance patterns {missing}")


def _read_policy_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise PolicyError(f"could not read/parse {path}: {exc}") from exc


def _parse_policy(raw: Any, *, lockfile_names: Iterable[str], ownership_formats: Mapping[str, str]) -> Policy:
    _require(isinstance(raw, dict), "policy root: must be a mapping")
    unknown = set(raw) - _TOP_LEVEL_KEYS - _OPTIONAL_TOP_LEVEL_KEYS - _SERVER_ONLY_TOP_LEVEL_KEYS
    _require(not unknown, f"policy root: unknown top-level keys {sorted(unknown)}")
    for required in _TOP_LEVEL_KEYS:
        _require(required in raw, f"policy root: missing required section {required!r}")
    _require(raw["version"] == 1, f"policy version: unsupported version {raw['version']!r}")

    path_patterns, extensions = _parse_allow(raw["allow"])
    size_gate = _parse_size_gate(raw["size_gate"])
    overrides = _parse_overrides(raw["overrides"])
    _require_ceilings_cover_globals(size_gate, overrides)
    deny = _parse_deny(raw["deny"], lockfile_names)
    attestations = _parse_attestations(raw.get("attestations", []), deny)
    return Policy(
        version=1,
        deny=deny,
        allow_path_patterns=path_patterns,
        allow_extensions=extensions,
        size_gate=size_gate,
        t1_subclasses=_parse_tiers(raw["tiers"]),
        overrides=overrides,
        familiarity=_parse_familiarity(raw["familiarity"]),
        ownership=_parse_ownership(raw["ownership"], ownership_formats),
        deny_exceptions=_parse_deny_exceptions(raw.get("deny_exceptions", {}), deny),
        attestations=attestations,
        bot_authors=_parse_bot_authors(raw.get("bot_authors", []), attestations),
    )


def load_policy(path: Path, *, lockfile_names: Iterable[str], ownership_formats: Mapping[str, str]) -> Policy:
    """Parse and validate one complete policy document, splicing code-derived data.

    `lockfile_names` are the deps_toolchain lockfile filenames owned by
    gates.py's DEPENDENCY_ECOSYSTEMS table; the loader re.escapes them and
    splices them into the deps_toolchain deny paths (they stay code-sourced,
    never copied into the YAML). `ownership_formats` maps each source-format
    name gates.py's OWNERSHIP_FORMATS registry knows how to build to its
    required locator key ("path" or "glob"); the loader validates every
    `ownership.sources[*]` format and locator pairing against it (same
    code-sourced pattern as lockfile_names). Raises PolicyError on any
    malformed input.
    """
    return _parse_policy(_read_policy_yaml(path), lockfile_names=lockfile_names, ownership_formats=ownership_formats)


def load_effective_policy(*, lockfile_names: Iterable[str], ownership_formats: Mapping[str, str]) -> Policy:
    """The shipped default with the repository's `.stamphog/policy.yml` merged onto it, validated as one document.

    Hosted runs, the server's pre-check and local runs all resolve the policy here. The server
    copies the repository's default-branch file into the tree as it is, so the merge happens once.
    """
    default = _read_policy_yaml(bundled_defaults_dir() / "policy.yml")
    _require(isinstance(default, dict), "shipped default policy: must be a mapping")
    overlay_path = repo_policy_path()
    merged = merge_policy(default, _read_policy_yaml(overlay_path)) if overlay_path.is_file() else default
    _assert_self_governance_floor(default, merged)
    policy = _parse_policy(merged, lockfile_names=lockfile_names, ownership_formats=ownership_formats)
    # The server writes each manifest from the default branch into the tree, after it removes the PR
    # head's copy, so a manifest is as trusted as the policy that names it.
    return with_issuer_paths(policy, repo_root())


# ── Per-folder override resolution ───────────────────────────────

FOLDER_PROSE_MAX_LEN = 2000
_PROSE_TRUNCATION_MARKER = "\n[... folder policy guidance truncated ...]"
_FOLDER_POLICY_FILENAME = "AGENT_APPROVALS.md"
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?(.*)\Z", re.DOTALL)


@dataclass(frozen=True)
class _FolderOverride:
    """Result of parsing a folder AGENT_APPROVALS.md."""

    max_files: int | None = None
    max_lines: int | None = None
    prose: str | None = None
    invalid: bool = False


def _scope_chain_for(
    file_path: str, root: Path, cache: dict[PurePosixPath, tuple[PurePosixPath, ...]]
) -> tuple[PurePosixPath, ...]:
    """Directories carrying an AGENT_APPROVALS.md at or above `file_path`, nearest first.

    A child folder file refines its ancestors rather than replacing them, so the
    whole ancestor chain governs the file, not just the nearest folder. Empty
    when no folder file governs the path (the file belongs to the global pool).
    Per-directory cache keeps this one stat per distinct directory: it maps a
    directory to the full chain of policy-bearing directories at or above it.
    """
    start = PurePosixPath(file_path).parent
    if start in cache:
        return cache[start]

    # Walk up until a directory already resolved (or the root), remembering the
    # directories we still have to stat.
    pending: list[PurePosixPath] = []
    tail: tuple[PurePosixPath, ...] = ()
    for rel in [start, *start.parents]:
        if rel in cache:
            tail = cache[rel]
            break
        pending.append(rel)

    # Fill the cache outermost-first so each directory builds on its parent's
    # chain; prepending keeps the whole chain nearest-first.
    for rel in reversed(pending):
        if (root / rel / _FOLDER_POLICY_FILENAME).is_file():
            tail = (rel, *tail)
        cache[rel] = tail
    return cache[start]


def _sanitize_folder_prose(raw: str) -> str:
    """Strip invisibles and cap folder prose, appending a marker when truncated."""
    cleaned = _INVISIBLE_CHARS_RE.sub("", raw).strip()
    if len(cleaned) > FOLDER_PROSE_MAX_LEN:
        return cleaned[:FOLDER_PROSE_MAX_LEN] + _PROSE_TRUNCATION_MARKER
    return cleaned


def _parse_folder_policy(path: Path, contract: dict[str, OverrideContract]) -> _FolderOverride:
    """Positive allow-list parse of a folder AGENT_APPROVALS.md.

    Reads ONLY the delegated keys from the `stamphog:` frontmatter block within
    contract ceilings; any bad frontmatter, undelegated key, or out-of-bounds
    value invalidates the whole file (frontmatter AND prose), never crashing.
    """
    try:
        text = path.read_text()
    except OSError:
        return _FolderOverride(invalid=True)

    frontmatter_match = _FRONTMATTER_RE.match(text)
    if frontmatter_match is None:
        return _FolderOverride(invalid=True)

    try:
        frontmatter = yaml.safe_load(frontmatter_match.group(1))
    except yaml.YAMLError:
        return _FolderOverride(invalid=True)
    if not isinstance(frontmatter, dict):
        return _FolderOverride(invalid=True)

    prose = _sanitize_folder_prose(frontmatter_match.group(2))

    stamphog = frontmatter.get("stamphog")
    if stamphog is None:
        # Advisory-only file: no delegated override, prose still applies.
        return _FolderOverride(prose=prose or None)
    if not isinstance(stamphog, dict):
        return _FolderOverride(invalid=True)

    # Positive allow-list: the only delegated paths are the size_gate ceilings.
    grants = _read_delegated_size_gate(stamphog, contract)
    if grants is None:
        return _FolderOverride(invalid=True)
    return _FolderOverride(max_files=grants.get("max_files"), max_lines=grants.get("max_lines"), prose=prose or None)


def _read_delegated_size_gate(stamphog: dict[str, Any], contract: dict[str, OverrideContract]) -> dict[str, int] | None:
    if set(stamphog) - {"size_gate"}:
        return None
    size_gate = stamphog.get("size_gate")
    if not isinstance(size_gate, dict) or not size_gate:
        return None
    grants: dict[str, int] = {}
    for key, value in size_gate.items():
        contract_key = _SIZE_GATE_DELEGATIONS.get(key) if isinstance(key, str) else None
        if contract_key is None or contract_key not in contract:
            return None
        if not isinstance(value, int) or isinstance(value, bool):
            return None
        if value < 1 or value > contract[contract_key].ceiling:
            return None
        grants[key] = value
    return grants


def resolve(policy: Policy, changed_files: list[str]) -> EffectivePolicy:
    """Resolve the per-scope size budgets for a PR's changed files.

    Every AGENT_APPROVALS.md at or above a changed file governs it. Each ceiling
    resolves on its own: a file counts against the nearest folder on its chain
    granting that ceiling, and against the global pool when the chain grants it
    nowhere (no folder file, prose-only, or only invalid grants). Lines and files
    therefore partition independently, so a folder raising one ceiling leaves its
    files in the global pool for the other. Advisory prose accumulates from
    every valid folder file on the chain of at least one changed file, outermost
    first so general guidance precedes specific. An invalid folder file is
    treated as absent - it grants nothing and adds no prose, but its ancestors
    still apply - and is reported in invalid_folder_files.
    """
    root = repo_root()
    dir_cache: dict[PurePosixPath, tuple[PurePosixPath, ...]] = {}
    parse_cache: dict[PurePosixPath, tuple[str, _FolderOverride]] = {}

    def parsed_for(scope_dir: PurePosixPath) -> tuple[str, _FolderOverride]:
        if scope_dir not in parse_cache:
            rel_path = (scope_dir / _FOLDER_POLICY_FILENAME).as_posix()
            parse_cache[scope_dir] = (rel_path, _parse_folder_policy(root / rel_path, policy.overrides))
        return parse_cache[scope_dir]

    # Files sharing a granting AGENT_APPROVALS.md pool into one budget, per
    # ceiling; a None bucket key is the global pool. The folder files touched by
    # any chain feed the prose and invalid-file reporting.
    file_buckets: dict[str | None, list[str]] = {}
    line_buckets: dict[str | None, list[str]] = {}
    file_ceilings: dict[str, int] = {}
    line_ceilings: dict[str, int] = {}
    on_chain: dict[str, _FolderOverride] = {}  # rel path -> parse, each file once
    for file_path in changed_files:
        file_scope: str | None = None
        line_scope: str | None = None
        for scope_dir in _scope_chain_for(file_path, root, dir_cache):
            rel_path, parsed = parsed_for(scope_dir)
            on_chain[rel_path] = parsed
            if parsed.invalid:
                continue
            if file_scope is None and parsed.max_files is not None:
                file_scope = rel_path
                file_ceilings[rel_path] = parsed.max_files
            if line_scope is None and parsed.max_lines is not None:
                line_scope = rel_path
                line_ceilings[rel_path] = parsed.max_lines
        file_buckets.setdefault(file_scope, []).append(file_path)
        line_buckets.setdefault(line_scope, []).append(file_path)

    prose_parts: list[tuple[str, str]] = []
    invalid_files: list[str] = []
    for rel_path, parsed in on_chain.items():
        if parsed.invalid:
            invalid_files.append(rel_path)
        elif parsed.prose:
            prose_parts.append((rel_path, parsed.prose))
    # Outermost first: shallower path depth wins, ties broken lexicographically.
    prose_parts.sort(key=lambda item: (item[0].count("/"), item[0]))
    invalid_files.sort()

    if len(prose_parts) == 1:
        folder_prose = prose_parts[0][1]
    elif prose_parts:
        folder_prose = "\n\n".join(f"[{path}]\n{prose}" for path, prose in prose_parts)
    else:
        folder_prose = None

    return EffectivePolicy(
        file_scopes=_scope_budgets(file_buckets, file_ceilings, policy.size_gate.max_files),
        line_scopes=_scope_budgets(line_buckets, line_ceilings, policy.size_gate.max_lines),
        folder_prose=folder_prose,
        invalid_folder_files=tuple(invalid_files),
    )


def _scope_budgets(
    buckets: dict[str | None, list[str]], ceilings: dict[str, int], global_ceiling: int
) -> tuple[ScopeBudget, ...]:
    """Folder budgets sorted by path, then the global pool - present even when empty."""
    overrides = [
        ScopeBudget(path=path, ceiling=ceilings[path], files=tuple(buckets[path]))
        for path in sorted(path for path in buckets if path is not None)
    ]
    return (*overrides, ScopeBudget(path=None, ceiling=global_ceiling, files=tuple(buckets.get(None, ()))))
