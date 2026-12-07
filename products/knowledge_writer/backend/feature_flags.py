import structlog
import posthoganalytics

from posthog.models.team import Team

logger = structlog.get_logger(__name__)

WRITER_FLAG = "knowledge-writer"
AGENT_LAUNCH_FLAG = "knowledge-writer-agent-launch"
OPEN_PULL_REQUESTS_FLAG = "knowledge-writer-open-prs"
OPEN_PULL_REQUESTS_AUTHORS_FLAG = "knowledge-writer-open-prs-authors"
DERIVED_KNOWLEDGE_FLAG = "knowledge-writer-derived-knowledge"
FACTS_WRITES_FLAG = "knowledge-writer-facts-writes"
FACTS_BRIEF_FLAG = "knowledge-writer-facts-brief"
DOCS_FEEDBACK_FLAG = "knowledge-writer-docs-feedback"


class WriterFlagUnreadable(Exception):
    pass


def is_writer_enabled(team_id: int) -> bool:
    team = Team.objects.filter(id=team_id).first()
    if team is None:
        return False
    return is_team_flag_enabled(WRITER_FLAG, team)


def is_agent_launch_enabled(team: Team) -> bool:
    return is_team_flag_enabled(AGENT_LAUNCH_FLAG, team)


def is_derived_knowledge_flag_enabled(team: Team) -> bool:
    return is_team_flag_enabled(DERIVED_KNOWLEDGE_FLAG, team)


def is_facts_writes_flag_enabled(team: Team) -> bool:
    return is_team_flag_enabled(FACTS_WRITES_FLAG, team)


def facts_writes_flag_state(team: Team) -> bool | None:
    return team_flag_state(FACTS_WRITES_FLAG, team)


def is_facts_brief_flag_enabled(team: Team) -> bool:
    return is_team_flag_enabled(FACTS_BRIEF_FLAG, team)


def docs_feedback_flag_state(team: Team) -> bool | None:
    return team_flag_state(DOCS_FEEDBACK_FLAG, team)


def open_pull_requests_flag_state(team: Team) -> bool | None:
    return team_flag_state(OPEN_PULL_REQUESTS_FLAG, team)


def open_pull_requests_author_flag_state(author_login: str) -> bool | None:
    login = author_login.lower()
    try:
        enabled = posthoganalytics.feature_enabled(
            OPEN_PULL_REQUESTS_AUTHORS_FLAG,
            f"github:{login}",
            person_properties={"github_login": login},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    except Exception:
        logger.exception("knowledge_writer_flag_check_failed", flag=OPEN_PULL_REQUESTS_AUTHORS_FLAG)
        return None
    return enabled if isinstance(enabled, bool) else None


def is_team_flag_enabled(flag: str, team: Team) -> bool:
    state = team_flag_state(flag, team)
    if state is None:
        raise WriterFlagUnreadable(flag)
    return state


def team_flag_state(flag: str, team: Team) -> bool | None:
    try:
        enabled = posthoganalytics.feature_enabled(
            flag,
            str(team.uuid),
            groups={"organization": str(team.organization_id)},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    except Exception:
        logger.exception("knowledge_writer_flag_check_failed", team_id=team.id, flag=flag)
        return None
    return enabled if isinstance(enabled, bool) else None
