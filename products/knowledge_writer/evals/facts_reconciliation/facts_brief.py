from __future__ import annotations

from collections.abc import Iterable

from posthog.dataclasses import frozen

from products.knowledge_writer.backend.facade.contracts import DocsRequest, TriagedFactsState
from products.knowledge_writer.backend.facade.enums import DocsChangeKind, DocsRequestSource
from products.knowledge_writer.backend.logic.docs_pages import docs_folder_page_key
from products.knowledge_writer.facts_cli.schema import ImpactClaimHit, ImpactOutput, ImpactPage, QueryMatch

from .server_eval import _format_triaged_codes_lines


@frozen
class FactsBrief:
    product_slug: str
    triaged_facts: TriagedFactsState
    query_matches: tuple[QueryMatch, ...]
    impact: ImpactOutput


def render_facts_brief(brief: FactsBrief) -> str:
    sections = (
        f"Facts brief for product `{brief.product_slug}`.",
        f"Triaged state:\n{_format_triaged_codes_lines(brief.triaged_facts)}",
        f"Facts matching the change (`facts query`):\n{_bullets(_query_match_line(match) for match in brief.query_matches)}",
        f"Pages and claims reached (`facts impact`):\n{_bullets(_impact_page_lines(page) for page in brief.impact.pages)}",
        f"Seams:\n{_bullets(f'- {seam.code} ({seam.product}): {seam.summary}' for seam in brief.impact.seams)}",
        "Procedures:\n"
        + _bullets(f"- {hit.id} ({hit.section_key}) via {hit.code}: {hit.goal}" for hit in brief.impact.procedures),
        "Use cases:\n" + _bullets(f"- {hit.key} via {hit.code}: {hit.goal}" for hit in brief.impact.use_cases),
    )
    return "\n\n".join(sections)


def facts_brief_request(
    brief: FactsBrief,
    *,
    summary: str,
    change_kind: DocsChangeKind,
    dedupe_id: str,
    source_url: str,
    source_repository: str,
    source_commit_sha: str,
    facts_base_sha: str,
    docs_url_prefix: str,
    docs_folders: tuple[str, ...],
) -> DocsRequest:
    return DocsRequest(
        source=DocsRequestSource.FACTS_BRIEF,
        source_url=source_url,
        evidence=f"{summary}\n\n{render_facts_brief(brief)}",
        change_kind=change_kind,
        suggested_page_urls=impact_page_urls(brief.impact, docs_url_prefix=docs_url_prefix, docs_folders=docs_folders),
        trigger_instructions="",
        dedupe_id=dedupe_id,
        source_repository=source_repository,
        source_commit_sha=source_commit_sha,
        product_slug=brief.product_slug,
        facts_base_sha=facts_base_sha,
        triaged_facts=brief.triaged_facts,
    )


def impact_page_urls(impact: ImpactOutput, *, docs_url_prefix: str, docs_folders: tuple[str, ...]) -> tuple[str, ...]:
    page_keys = (docs_folder_page_key(page.page, docs_folders) for page in impact.pages)
    return tuple(dict.fromkeys(f"{docs_url_prefix}{page_key}" for page_key in page_keys if page_key is not None))


def _bullets(lines: Iterable[str]) -> str:
    return "\n".join(lines) or "- none"


def _query_match_line(match: QueryMatch) -> str:
    pins = ", ".join(f"{pin.path}#{pin.symbol}" for pin in match.pins)
    flag = f", behind flag `{match.flag}`" if match.flag else ""
    pinned = f"\n  pinned to {pins}" if pins else ""
    return f"- {match.code} ({match.state.value}, {match.surface}{flag}): {match.summary}{pinned}"


def _impact_page_lines(page: ImpactPage) -> str:
    product = f" ({page.product})" if page.product else ""
    claims = "\n".join(_impact_claim_line(claim) for claim in page.claims)
    return f"- {page.page}{product}\n{claims}" if claims else f"- {page.page}{product}"


def _impact_claim_line(claim: ImpactClaimHit) -> str:
    reached = f", reached {claim.direction} via {', '.join(claim.via)}" if claim.direction else ""
    return f"  - {claim.claim_id} line {claim.line} ({claim.state.value}{reached}), facts {', '.join(claim.codes)}: {claim.text}"
