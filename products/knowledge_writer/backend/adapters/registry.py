from ..facade.contracts import Adapter
from ..facade.enums import DocsRequestSource
from .command_tag import CommandTagAdapter
from .query import QueryAdapter
from .repo_merge import RepoMergeAdapter

REGISTRY: dict[DocsRequestSource, Adapter] = {
    DocsRequestSource.COMMAND_TAG: CommandTagAdapter(),
    DocsRequestSource.QUERY: QueryAdapter(),
    DocsRequestSource.REPO_MERGE: RepoMergeAdapter(),
}
