from typing import ClassVar

from ..facade.enums import DocsRequestSource
from .repo_merge import MERGED_CHANGE_EVIDENCE_INSTRUCTIONS


class FactsBriefAdapter:
    source: ClassVar[DocsRequestSource] = DocsRequestSource.FACTS_BRIEF
    instructions: ClassVar[str] = (
        "A code change landed, and the evidence carries a facts brief: what the facts register already knows about it. "
        "Start from the brief. Its impact pages and the claims on them are where the docs repeat what changed, "
        "and its query hits name the facts the change touches. The brief says where to look; the code decides what is true, "
        "so read the source diff and the code it touches before you edit a page."
    )
    evidence_instructions: ClassVar[str] = MERGED_CHANGE_EVIDENCE_INSTRUCTIONS
