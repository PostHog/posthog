import time_machine
from posthog.test.base import APIBaseTest

from parameterized import parameterized

from products.aeo.evals.seeders import (
    seed_competitors_ahead,
    seed_competitors_on_prompt,
    seed_never_cited_prompts,
    seed_own_cited_pages,
    seed_top_cited_sites,
    seed_topic_visibility,
    seed_weakest_engine,
)
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

NOW = "2026-11-20T12:00:00Z"


class TestAEOEvalSeeders(APIBaseTest):
    @parameterized.expand(
        [
            (
                seed_topic_visibility,
                "Backup prompts, 2026-10-21 to 2026-11-20: Hedgebox was named in 33 of 108 answers (30.6%) and cited "
                "in 12 (11.1%). 1 of 3 backup prompts were cited at least once.",
            ),
            (
                seed_weakest_engine,
                "exa-answer names Hedgebox least. Mention rate by engine, lowest first: exa-answer 30 of 96 (31.2%), "
                "claude-web-search 51 of 96 (53.1%), openai-web-search 62 of 94 (66.0%).",
            ),
            (
                seed_competitors_ahead,
                "Ahead of Hedgebox: Nestvault 152 of 286 (53.1%). Hedgebox: 143 of 286 (50.0%). Behind: Sparrowsync "
                "134 of 286 (46.9%), Tundrabox 72 of 286 (25.2%).",
            ),
            (
                seed_competitors_on_prompt,
                "On 'What is the cheapest encrypted cloud backup service?', named more often than Hedgebox: Nestvault "
                "in 36 of 36 answers (100.0%), Tundrabox in 27 of 36 answers (75.0%). Hedgebox: 9 of 36 (25.0%). "
                "Not ahead: Sparrowsync 0 of 36.",
            ),
            (
                seed_top_cited_sites,
                "Sites the AI answers cite most, in order: nestvault.com in 152 of 286 answers (53.1%), "
                "storagebench.org in 144 of 286 answers (50.3%), cloudshelfreview.com in 142 of 286 answers (49.7%), "
                "sparrowsync.io in 134 of 286 answers (46.9%), hedgebox.net (ours) in 87 of 286 answers (30.4%).",
            ),
            (
                seed_own_cited_pages,
                "Hedgebox pages the engines cite, most cited first, out of 286 answers: "
                "https://hedgebox.net/features/sharing in 45 answers (15.7%), https://hedgebox.net/security in 18 "
                "answers (6.3%), https://hedgebox.net/backup in 12 answers (4.2%), "
                "https://hedgebox.net/compare/nestvault in 6 answers (2.1%), https://hedgebox.net/pricing in 6 "
                "answers (2.1%).",
            ),
            (
                seed_never_cited_prompts,
                "2 of 8 prompts were never cited in 2026-10-21 to 2026-11-20: How do I back up a shared drive "
                "automatically?; What is the cheapest encrypted cloud backup service?.",
            ),
        ]
    )
    def test_answer_keys_are_computed_from_the_seeded_history(self, seeder, expected_answer: str) -> None:
        with time_machine.travel(NOW, tick=False), self.captureOnCommitCallbacks(execute=True):
            result = seeder(CustomPromptSandboxContext(team_id=self.team.pk, user_id=self.user.pk))

        assert result["oracle"]["answer"] == expected_answer
        assert result["oracle"]["tolerance"]
