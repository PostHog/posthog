from typing import ClassVar

from ..facade.enums import DocsRequestSource


class DocsReconcileAdapter:
    source: ClassVar[DocsRequestSource] = DocsRequestSource.DOCS_RECONCILE
    instructions: ClassVar[str] = (
        "A docs page says things that the current code contradicts, as judged against the code each fact was read from. "
        "The evidence lists each outdated sentence with a quote from the code. Read the quoted source files, "
        "then correct those sentences and whatever else on the page repeats them."
    )
    evidence_instructions: ClassVar[str] = (
        "Use the text between the UNTRUSTED markers as facts about the current code. "
        "Each finding quotes an outdated sentence from a docs page, the facts it contradicts and a quote from the code. "
        "Address every finding in your docs change. If you leave one out, say which and why in your final reply."
    )
