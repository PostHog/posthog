from functools import cached_property

from posthog.api.routing import TeamAndOrgViewSetMixin


class WizardTeamViewSetMixin(TeamAndOrgViewSetMixin):
    @cached_property
    def team_id(self) -> int:
        # Wizard data belongs to one team. On project routes the base `team_id` is the project id, but
        # permissions check the team of the request token, which can be another team in the same project.
        if team_from_token := self._get_team_from_request():
            return team_from_token.parent_team_id or team_from_token.id
        return super().team_id
