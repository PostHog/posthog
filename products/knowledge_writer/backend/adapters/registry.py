from ..facade.contracts import Adapter
from ..facade.enums import DocsRequestSource
from .command_tag import CommandTagAdapter
from .docs_report import DocsReportAdapter
from .repo_merge import RepoMergeAdapter

REGISTRY: dict[DocsRequestSource, Adapter] = {
    DocsRequestSource.COMMAND_TAG: CommandTagAdapter(),
    DocsRequestSource.DOCS_REPORT: DocsReportAdapter(),
    DocsRequestSource.REPO_MERGE: RepoMergeAdapter(),
}
