from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ReportResearchContext(BaseModel):
    mode: Literal["code", "data_only"]
    repository_status: Literal[
        "available", "no_integration", "no_repositories", "selection_unresolved", "github_unavailable"
    ]


class RepositoryDiscoveryScope(BaseModel):
    source_repositories: list[str]
    require_private_destination: bool
    provisional_repository: str | None = None
    target_verified_by_research: bool = False


class RepoSelectionResult(BaseModel):
    """Outcome of repository selection: the chosen repo (or none) and why.

    Lives in this leaf module (pydantic only) so it can be shared by dependency-light consumers
    — notably the Signals artefact schema registry — without pulling in the sandbox/LLM runtime
    that `agent.py` imports.
    """

    repository: str | None = Field(
        description="Selected repository in 'owner/repo' format, or null if none of the candidates are relevant."
    )
    discovery_scope: RepositoryDiscoveryScope | None = None
    blocked_reason: str | None = Field(
        default=None, description="Server-recorded access blocker; null for unresolved selection."
    )
    research_context: ReportResearchContext | None = Field(
        default=None, description="Server-recorded code availability during report research; null for older reports."
    )
    reason: str = Field(
        description=(
            "Why this repository was selected (or why none matched). When cache queries were made, "
            "cite the specific path matches, README excerpts, or description content that drove the "
            "decision. When no query was made, justify why the choice was unambiguous from the "
            "context and repo names alone."
        )
    )
    # Set by `select_repository` after the sandbox session, never by the LLM (it is stripped from
    # the prompt's JSON schema). Optional with a default so persisted results and in-flight
    # Temporal payloads from before the field existed still validate.
    task_id: str | None = Field(
        default=None,
        description="UUID of the sandbox task that performed the selection, when an agent ran.",
    )
    # Inferring a repo from content is weaker evidence than a caller naming one: it says "this is the
    # repo a person would target", not "open a PR here". Autostart needs the second, so an inferred
    # selection is a target for a human-triggered run only.
    autostart_eligible: bool = Field(
        default=True,
        description="Whether this selection may start an implementation task without a person asking for one.",
    )
