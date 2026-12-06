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
                "Backup prompts, 2026-10-21 to 2026-11-20: Hedgebox was named in 31 of 78 answers (39.7%) and cited "
                "in 10 (12.8%). 1 of 3 backup prompts were cited at least once.",
            ),
            (
                seed_weakest_engine,
                "claude-web-search names Hedgebox least. Mention rate by engine, lowest first: claude-web-search 45 of "
                "96 (46.9%), exa-answer 16 of 32 (50.0%), openai-web-search 48 of 90 (53.3%).",
            ),
            (
                seed_competitors_ahead,
                "Ahead of Hedgebox: Nestvault 113 of 218 (51.8%). Hedgebox: 109 of 218 (50.0%). Behind: Sparrowsync "
                "102 of 218 (46.8%), Tundrabox 56 of 218 (25.7%).",
            ),
            (
                seed_competitors_on_prompt,
                "On 'What is the cheapest encrypted cloud backup service?', named more often than Hedgebox: Nestvault "
                "in 25 of 25 answers (100.0%), Tundrabox in 21 of 25 answers (84.0%). Hedgebox: 10 of 25 (40.0%). "
                "Not ahead: Sparrowsync 0 of 25.",
            ),
            (
                seed_top_cited_sites,
                "Sites the AI answers cite most, in order: nestvault.com in 113 of 218 answers (51.8%), "
                "storagebench.org in 112 of 218 answers (51.4%), cloudshelfreview.com in 106 of 218 answers (48.6%), "
                "sparrowsync.io in 102 of 218 answers (46.8%), hedgebox.net (ours) in 70 of 218 answers (32.1%).",
            ),
            (
                seed_own_cited_pages,
                "Hedgebox pages the engines cite, most cited first, out of 218 answers: "
                "https://hedgebox.net/features/sharing in 34 answers (15.6%), https://hedgebox.net/security in 16 "
                "answers (7.3%), https://hedgebox.net/backup in 10 answers (4.6%), "
                "https://hedgebox.net/compare/nestvault in 6 answers (2.8%), https://hedgebox.net/pricing in 4 "
                "answers (1.8%).",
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
