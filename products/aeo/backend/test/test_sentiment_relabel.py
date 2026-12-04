import uuid
import datetime as dt
from io import StringIO
from typing import Any

from posthog.test.base import BaseTest

from django.core.management import call_command
from django.utils import timezone

from posthog.models.team import Team

from products.aeo.backend.facade.contracts import BrandKind, BrandSource, BrandStatus
from products.aeo.backend.models import AEOBrand, AEOCheckBrand, AEOCitationCheck, AEOPrompt
from products.aeo.backend.sentiment import UNSCORABLE
from products.aeo.backend.sentiment_relabel import ClearedSentiment, clear_sentiment

SCORED: dict[str, Any] = {
    "brand_sentiment": "neutral",
    "brand_sentiment_score": 0.8,
    "brand_sentiment_sentences": [{"start": 0, "end": 7, "label": "neutral", "score": 0.8}],
}


class TestClearSentiment(BaseTest):
    def _check(self, *, team: Team | None = None, days_ago: int = 1, **fields: Any) -> AEOCitationCheck:
        team = team or self.team
        prompt = AEOPrompt.objects.for_team(team.id).create(
            team=team, prompt=f"p{uuid.uuid4()}", prompt_hash=uuid.uuid4().hex, prompt_source=AEOPrompt.Source.MANUAL
        )
        check = AEOCitationCheck.objects.for_team(team.id).create(
            team=team,
            prompt=prompt,
            run_id=uuid.uuid4(),
            prompt_text=prompt.prompt,
            prompt_source=prompt.prompt_source,
            prompt_hash=prompt.prompt_hash,
            engine="exa-answer",
            model="exa-answer",
            answer_text="Example is fine.",
            **fields,
        )
        AEOCitationCheck.objects.for_team(team.id).filter(id=check.id).update(
            created_at=timezone.now() - dt.timedelta(days=days_ago)
        )
        return check

    def _brand(self, domain: str, kind: BrandKind) -> AEOBrand:
        return AEOBrand.objects.for_team(self.team.id).create(
            team=self.team,
            name=domain,
            domain=domain,
            kind=kind,
            status=BrandStatus.CONFIRMED,
            source=BrandSource.MANUAL,
        )

    def _row(self, brand: AEOBrand, sentiment: str | None, *, days_ago: int = 1) -> AEOCheckBrand:
        return AEOCheckBrand.objects.for_team(self.team.id).create(
            team=self.team,
            citation_check=self._check(days_ago=days_ago),
            brand=brand,
            created_at=timezone.now() - dt.timedelta(days=days_ago),
            mentioned=True,
            cited=False,
            retrieved=False,
            answer_length=16,
            matched_by="name",
            sentiment=sentiment,
            sentiment_score=0.8 if sentiment else None,
        )

    def test_clears_the_labels_the_sentiment_run_will_score_again(self) -> None:
        recent = self._check(**SCORED)
        # Past the sentiment run's backlog window: cleared, it would never be scored again.
        too_old = self._check(days_ago=40, **SCORED)
        other_team = self._check(team=Team.objects.create(organization=self.organization, name="Other"), **SCORED)
        rival = self._brand("rival.io", BrandKind.COMPETITOR)
        own = self._brand("example.com", BrandKind.OWN)
        rows = {
            "labeled": self._row(rival, "positive"),
            "unscorable": self._row(rival, UNSCORABLE),
            "own": self._row(own, "positive"),
            "too_old": self._row(rival, "positive", days_ago=40),
        }

        assert clear_sentiment(self.team.id, dry_run=True) == ClearedSentiment(checks=1, brand_rows=2)
        assert AEOCitationCheck.objects.for_team(self.team.id).get(id=recent.id).brand_sentiment == "neutral"

        with self.captureOnCommitCallbacks(execute=True):
            assert clear_sentiment(self.team.id, batch_size=1) == ClearedSentiment(checks=1, brand_rows=2)

        checks = AEOCitationCheck.objects.unscoped().in_bulk([recent.id, too_old.id, other_team.id])
        assert [
            (checks[check.id].brand_sentiment, checks[check.id].brand_sentiment_sentences)
            for check in (recent, too_old, other_team)
        ] == [
            (None, None),
            ("neutral", SCORED["brand_sentiment_sentences"]),
            ("neutral", SCORED["brand_sentiment_sentences"]),
        ]
        sentiments = dict(AEOCheckBrand.objects.for_team(self.team.id).values_list("id", "sentiment"))
        assert {name: sentiments[row.id] for name, row in rows.items()} == {
            "labeled": None,
            "unscorable": None,
            "own": "positive",
            "too_old": "positive",
        }
        assert clear_sentiment(self.team.id) == ClearedSentiment(checks=0, brand_rows=0)

    def test_command_dry_run_reports_and_clears_nothing(self) -> None:
        check = self._check(**SCORED)
        out = StringIO()

        call_command("relabel_aeo_sentiment", "--team-id", str(self.team.id), "--dry-run", stdout=out)

        assert f"team {self.team.id}: 1 check labels and 0 brand row labels would be cleared" in out.getvalue()
        assert AEOCitationCheck.objects.for_team(self.team.id).get(id=check.id).brand_sentiment == "neutral"
