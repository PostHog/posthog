from typing import ClassVar

from ..facade.enums import DocsRequestSource


class DocsReconcileAdapter:
    source: ClassVar[DocsRequestSource] = DocsRequestSource.DOCS_RECONCILE
    instructions: ClassVar[str] = (
        "A docs page says things that the current code contradicts, as judged against the code each fact was read from. "
        "The evidence lists each outdated sentence with a quote from the code. Read the quoted source files, "
        "then correct those sentences and whatever else on the page repeats them."
    )
