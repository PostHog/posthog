from ..facade.contracts import Adapter
from ..facade.enums import DocsRequestSource
from .command_tag import CommandTagAdapter
from .docs_feedback import DocsFeedbackAdapter
from .repo_merge import RepoMergeAdapter

REGISTRY: dict[DocsRequestSource, Adapter] = {
    DocsRequestSource.COMMAND_TAG: CommandTagAdapter(),
    DocsRequestSource.DOCS_FEEDBACK: DocsFeedbackAdapter(),
    DocsRequestSource.REPO_MERGE: RepoMergeAdapter(),
}
