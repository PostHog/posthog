import logging
from collections.abc import Sequence

from billiard.exceptions import SoftTimeLimitExceeded
from owners_yaml.codeowners import CODEOWNERS_LOCATIONS, MAX_CODEOWNERS_BYTES, parse_codeowners_line

from posthog.models.integration import GitHubIntegration

logger = logging.getLogger(__name__)


def codeowners_for_paths(
    github: GitHubIntegration, repository: str, paths: Sequence[str], *, ref: str | None = None
) -> dict[str, tuple[str, ...]]:
    for location in CODEOWNERS_LOCATIONS:
        try:
            file = (
                github.get_file_contents(repository, location, ref=ref)
                if ref is not None
                else github.get_file_contents(repository, location)
            )
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.exception("Could not read CODEOWNERS from %s", repository)
            return {}
        if file is not None:
            break
    else:
        return {}

    content = file["content"]
    if len(content.encode("utf-8")) >= MAX_CODEOWNERS_BYTES:
        return {}
    rules = [parsed for line in content.splitlines() if (parsed := parse_codeowners_line(line))]
    return {path: next((owners for matcher, owners in reversed(rules) if matcher.test(path)), ()) for path in paths}
