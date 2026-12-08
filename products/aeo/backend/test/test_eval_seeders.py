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
                "Backup prompts, 2026-10-21 to 2026-11-20: Hedgebox was named in 33 of 102 answers (32.4%) and cited "
                "in 12 (11.8%). 1 of 3 backup prompts were cited at least once.",
            ),
            (
                seed_weakest_engine,
                "exa-answer names Hedgebox least. Mention rate by engine, lowest first: exa-answer 30 of 96 (31.2%), "
                "claude-web-search 51 of 96 (53.1%), openai-web-search 63 of 90 (70.0%).",
            ),
            (
                seed_competitors_ahead,
                "Ahead of Hedgebox: Nestvault 147 of 282 (52.1%). Hedgebox: 144 of 282 (51.1%). Behind: Sparrowsync "
                "132 of 282 (46.8%), Tundrabox 72 of 282 (25.5%).",
            ),
            (
                seed_competitors_on_prompt,
                "On 'What is the cheapest encrypted cloud backup service?', named more often than Hedgebox: Nestvault "
                "in 33 of 33 answers (100.0%), Tundrabox in 27 of 33 answers (81.8%). Hedgebox: 9 of 33 (27.3%). "
                "Not ahead: Sparrowsync 0 of 33.",
            ),
            (
                seed_top_cited_sites,
                "Sites the AI answers cite most, in order: nestvault.com in 147 of 282 answers (52.1%), "
                "storagebench.org in 144 of 282 answers (51.1%), cloudshelfreview.com in 138 of 282 answers (48.9%), "
                "sparrowsync.io in 132 of 282 answers (46.8%), hedgebox.net (ours) in 87 of 282 answers (30.9%).",
            ),
            (
                seed_own_cited_pages,
                "Hedgebox pages the engines cite, most cited first, out of 282 answers: "
                "https://hedgebox.net/features/sharing in 45 answers (16.0%), https://hedgebox.net/security in 18 "
                "answers (6.4%), https://hedgebox.net/backup in 12 answers (4.3%), "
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
