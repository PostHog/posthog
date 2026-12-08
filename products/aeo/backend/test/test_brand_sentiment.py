import time
import uuid
import asyncio
import datetime as dt
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from asgiref.sync import sync_to_async
from temporalio.testing import ActivityEnvironment

from posthog.models.organization import Organization
from posthog.models.scoping import team_scope
from posthog.models.team import Team
from posthog.onnx_model_integrity import ModelIntegrityError
from posthog.redis import TEST_clear_clients
from posthog.temporal.ai_observability.sentiment.tests.test_model import bake
from posthog.token_bucket import Budget, TEST_reset_scripts

from products.aeo.backend import aspect_model, sentiment_shadow
from products.aeo.backend.brand import brand_pattern, names_brand
from products.aeo.backend.catalog import own_domains
from products.aeo.backend.engines import CitationCheck, own_domains_key
from products.aeo.backend.facade.contracts import BrandKind, BrandSource, BrandStatus, CheckMode
from products.aeo.backend.models import AEOBrand, AEOCheckBrand, AEOCitationCheck, AEOPrompt
from products.aeo.backend.runner import run_citation_checks
from products.aeo.backend.seeding import PromptCandidate, upsert_prompts
from products.aeo.backend.sentiment import SENTIMENT_LABELER, UNSCORABLE, brand_sentences, mention_sentences
from products.aeo.backend.sentiment_shadow import ShadowMention, _jev_labels
from products.aeo.backend.temporal.brand_sentiment import (
    AEOBrandSentimentInputs,
    _shadow_brand,
    backlog_continues,
    classify_aeo_brand_sentiment,
)
from products.aeo.backend.test.factories import create_own_brand, store_what_the_runner_stores
from products.ml_inference.backend.facade.contracts import ChoiceAnswer, DecisionAnswer, DecisionRequest, DecisionResult

_MODULE = "products.aeo.backend.temporal.brand_sentiment"
_ASPECT = "products.aeo.backend.aspect_model"
_TRACKING_FLAG = "products.aeo.backend.tasks.tasks.feature_enabled_or_false"
_CURRENT_KEY = own_domains_key(["example.com"])


@pytest.fixture(autouse=True)
def _citation_tracking_flag_on() -> Iterator[None]:
    TEST_clear_clients()
    TEST_reset_scripts()
    with patch(_TRACKING_FLAG, return_value=True):
        yield


def _team() -> Team:
    organization = Organization.objects.create(name="aeo sentiment org")
    return Team.objects.create(organization=organization, name="aeo sentiment team")


def _check(team: Team, prompt: AEOPrompt, run_id: uuid.UUID, answer_text: str | None, **fields) -> AEOCitationCheck:
    fields.setdefault("own_domains_key", _CURRENT_KEY)
    if not fields.get("check_failed"):
        fields.setdefault("names_brand", names_brand(answer_text, own_domains(team.pk)))
    with team_scope(team.pk):
        return AEOCitationCheck.objects.create(
            team=team,
            prompt=prompt,
            run_id=run_id,
            prompt_text=prompt.prompt,
            prompt_source=prompt.prompt_source,
            prompt_hash=prompt.prompt_hash,
            engine="exa-answer",
            model="exa-answer",
            answer_text=answer_text,
            **fields,
        )


def _seed_run(team: Team) -> tuple[uuid.UUID, dict[str, AEOCitationCheck]]:
    with team_scope(team.pk):
        prompt = AEOPrompt.objects.create(
            team=team, prompt="best tool?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
        )
    run_id = uuid.uuid4()
    return run_id, {
        "praise": _check(team, prompt, run_id, "Example is fast. Rival is slow."),
        "two_sentences": _check(team, prompt, run_id, "Example is slow. Still, Example is cheap."),
        "no_brand": _check(team, prompt, run_id, "Rival is the only option."),
        "failed": _check(team, prompt, run_id, None, check_failed=True),
        "scored": _check(
            team,
            prompt,
            run_id,
            "Example again.",
            brand_sentiment="neutral",
            brand_sentiment_score=0.5,
            brand_sentiment_sentences=[{"start": 0, "end": 14, "label": "neutral", "score": 0.5}],
            brand_sentiment_labeler=SENTIMENT_LABELER,
        ),
        "other_run": _check(team, prompt, uuid.uuid4(), "Example elsewhere."),
        "no_brand_backlog": _check(team, prompt, uuid.uuid4(), "Rival elsewhere."),
        "too_old": _check(team, prompt, uuid.uuid4(), "Example long ago."),
        # Waits for the own-citation reconcile, which re-keys it.
        "stale_key": _check(team, prompt, run_id, "Example is stale.", own_domains_key=own_domains_key(["old.com"])),
        # Recorded before `names_brand` existed, so it waits for the own-citation reconcile to fill it.
        "unflagged": _check(team, prompt, uuid.uuid4(), "Example before the flag.", names_brand=None),
    }


def _add_rival_rows(team: Team, checks: list[AEOCitationCheck]) -> None:
    with team_scope(team.pk):
        AEOBrand.objects.create(
            team=team,
            name="Rival",
            domain="rival.io",
            kind=BrandKind.COMPETITOR,
            status=BrandStatus.CONFIRMED,
            source=BrandSource.MANUAL,
        )
    for check in checks:
        store_what_the_runner_stores(check.id)


def _age(check: AEOCitationCheck, days: int) -> None:
    with team_scope(check.team_id):
        AEOCitationCheck.objects.filter(id=check.id).update(created_at=timezone.now() - dt.timedelta(days=days))


def _result(**probabilities: float) -> dict[str, float]:
    return probabilities


@contextmanager
def _aspect_model(classify: object) -> Iterator[None]:
    """The aspect model, loaded, with `classify` standing in for its inference: (sentences, brand) -> probabilities."""
    with patch(f"{_ASPECT}.load"), patch(f"{_ASPECT}.classify", classify):
        yield


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_activity_scores_the_runs_answers_then_the_recent_unscored_backlog(settings) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")
    run_id, checks = await sync_to_async(_seed_run)(team)
    await sync_to_async(_age)(checks["other_run"], 10)
    await sync_to_async(_age)(checks["no_brand_backlog"], 20)
    await sync_to_async(_age)(checks["too_old"], 31)
    classify = MagicMock(
        side_effect=[
            [_result(positive=0.9, neutral=0.08, negative=0.02)],
            [_result(positive=0.02, neutral=0.01, negative=0.97), _result(positive=0.75, neutral=0.2, negative=0.05)],
            [_result(positive=0.1, neutral=0.85, negative=0.05)],
        ]
    )

    # Cap of 4 leaves one backlog slot after the run's own rows. The older brand-less backlog row
    # must not take it from the newer answer that names the brand.
    with (
        _aspect_model(classify),
        patch(f"{_MODULE}.MAX_ROWS_PER_RUN", 4),
    ):
        result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )

    assert result == {"scored": 3, "answers": 3, "brands_scored": 0}
    assert [call.args[0] for call in classify.call_args_list] == [
        ["Example is fast."],
        ["Example is slow.", "Still, Example is cheap."],
        ["Example elsewhere."],
    ]

    def sentiments() -> dict[str, tuple[str | None, float | None]]:
        with team_scope(team.pk):
            rows = AEOCitationCheck.objects.in_bulk([check.id for check in checks.values()])
        return {
            name: (rows[check.id].brand_sentiment, rows[check.id].brand_sentiment_score)
            for name, check in checks.items()
        }

    def sentences(name: str) -> list[tuple[str, str, float]] | None:
        with team_scope(team.pk):
            check = AEOCitationCheck.objects.get(id=checks[name].id)
        if check.brand_sentiment_sentences is None:
            return None
        return [
            ((check.answer_text or "")[sentence["start"] : sentence["end"]], sentence["label"], sentence["score"])
            for sentence in check.brand_sentiment_sentences
        ]

    assert await sync_to_async(sentences)("two_sentences") == [
        ("Example is slow.", "negative", 0.97),
        ("Still, Example is cheap.", "positive", 0.75),
    ]
    assert await sync_to_async(sentences)("no_brand") is None
    # A recommendation with a caveat is mixed, stored as positive and scored on its strongest positive sentence.
    assert await sync_to_async(sentiments)() == {
        "praise": ("positive", 0.9),
        "two_sentences": ("positive", 0.75),
        "no_brand": (None, None),
        "failed": (None, None),
        "scored": ("neutral", 0.5),
        "other_run": ("neutral", 0.85),
        "no_brand_backlog": (None, None),
        "too_old": (None, None),
        "stale_key": (None, None),
        "unflagged": (None, None),
    }


def _seed_competitor_answers(team: Team) -> tuple[uuid.UUID, AEOCitationCheck, AEOCitationCheck]:
    create_own_brand(team, "example.com")
    with team_scope(team.pk):
        AEOBrand.objects.create(
            team=team,
            name="Rival",
            domain="rival.io",
            kind=BrandKind.COMPETITOR,
            status=BrandStatus.CONFIRMED,
            source=BrandSource.MANUAL,
        )
        prompt = AEOPrompt.objects.create(
            team=team, prompt="best tool?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
        )
    run_id = uuid.uuid4()
    recent = _check(team, prompt, run_id, "Example is fast. Rival is slow and pricey.")
    old = _check(team, prompt, uuid.uuid4(), "Rival long ago.")
    _age(old, 31)
    for check in (recent, old):
        store_what_the_runner_stores(check.id)
    return run_id, recent, old


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_activity_scores_each_other_brand_on_the_sentences_that_name_it(settings) -> None:
    team = await sync_to_async(_team)()
    run_id, recent, old = await sync_to_async(_seed_competitor_answers)(team)
    classify = MagicMock(
        side_effect=[
            [_result(positive=0.9, neutral=0.08, negative=0.02)],
            [_result(positive=0.02, neutral=0.01, negative=0.97)],
        ]
    )

    with _aspect_model(classify):
        result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )

    assert result == {"scored": 1, "answers": 1, "brands_scored": 1}
    # The own brand's sentence and the competitor's are classified apart, each against its own name, so praise of
    # one is never the other's.
    assert [call.args for call in classify.call_args_list] == [
        (["Example is fast."], "Example"),
        (["Rival is slow and pricey."], "Rival"),
    ]

    def brand_sentiments() -> set[tuple[str, str, str | None]]:
        with team_scope(team.pk):
            rows = AEOCheckBrand.objects.filter(team=team).values_list(
                "citation_check_id", "brand__domain", "sentiment"
            )
        names = {recent.id: "recent", old.id: "old"}
        return {(names[check_id], domain, sentiment) for check_id, domain, sentiment in rows}

    # The own brand's row stays empty, because its sentiment is on the check, and the old answer is past the window.
    assert await sync_to_async(brand_sentiments)() == {
        ("recent", "example.com", None),
        ("recent", "rival.io", "negative"),
        ("old", "rival.io", None),
    }


def _seed_another_brand_after_the_competitor(team: Team) -> AEOCitationCheck:
    _, recent, _ = _seed_competitor_answers(team)
    _age(recent, 2)
    with team_scope(team.pk):
        AEOBrand.objects.create(
            team=team,
            name="Gadget",
            domain="gadget.com",
            kind=BrandKind.UNKNOWN,
            status=BrandStatus.SUGGESTED,
            source=BrandSource.MANUAL,
        )
        prompt = AEOPrompt.objects.get(team=team)
    newer = _check(team, prompt, uuid.uuid4(), "Gadget is fine.")
    store_what_the_runner_stores(newer.id)
    # Labeled before labeler versions were stored, so the run scores it again.
    with team_scope(team.pk):
        AEOCheckBrand.objects.filter(team=team, citation_check=recent, brand__domain="rival.io").update(
            sentiment="positive", sentiment_score=0.8
        )
    return newer


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_competitor_rows_are_rescored_before_newer_rows_of_other_brands(settings) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(_seed_another_brand_after_the_competitor)(team)
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.01, neutral=0.02, negative=0.97) for _ in texts]
    )

    with (
        _aspect_model(classify),
        patch(f"{_MODULE}.MAX_ROWS_PER_RUN", 1),
    ):
        await ActivityEnvironment().run(classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id))

    def labels() -> set[tuple[str, str | None, str | None]]:
        with team_scope(team.pk):
            rows = AEOCheckBrand.objects.filter(team=team, brand__domain__in=["rival.io", "gadget.com"]).values_list(
                "brand__domain", "sentiment", "sentiment_labeler"
            )
            return set(rows)

    # The old answer's competitor row is past the window, and the newer brand waits for the next pass.
    assert await sync_to_async(labels)() == {
        ("rival.io", "negative", SENTIMENT_LABELER),
        ("rival.io", None, None),
        ("gadget.com", None, None),
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_competitor_named_only_after_its_stored_links_is_scored_on_its_prose(settings) -> None:
    team = await sync_to_async(_team)()
    run_id, _, _ = await sync_to_async(_seed_competitor_answers)(team)

    def seed() -> AEOCitationCheck:
        with team_scope(team.pk):
            prompt = AEOPrompt.objects.get(team=team)
        links = " ".join(f"https://rival.io/page-{index}" for index in range(12))
        check = _check(team, prompt, run_id, f"Sources: {links}\n\nRival is slow.")
        store_what_the_runner_stores(check.id)
        return check

    linked = await sync_to_async(seed)()
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.01, neutral=0.02, negative=0.97) for _ in texts]
    )

    with _aspect_model(classify):
        await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )

    sentiment = await sync_to_async(
        lambda: (
            AEOCheckBrand.objects.for_team(team.id)
            .values_list("sentiment", flat=True)
            .get(citation_check=linked, brand__domain="rival.io")
        )
    )()
    assert sentiment == "negative"
    assert (["Rival is slow."], "Rival") in [call.args for call in classify.call_args_list]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_each_sentence_is_read_against_the_own_brand_it_names(settings) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")
    await sync_to_async(create_own_brand)(team, "other.com")
    run_id, _ = await sync_to_async(_seed_run)(team)

    def seed() -> None:
        with team_scope(team.pk):
            prompt = AEOPrompt.objects.get(team=team)
        _check(
            team,
            prompt,
            run_id,
            "Example is basic. Other is excellent.",
            own_domains_key=own_domains_key(["example.com", "other.com"]),
        )

    await sync_to_async(seed)()
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.1, neutral=0.8, negative=0.1) for _ in texts]
    )

    with _aspect_model(classify), patch(f"{_MODULE}.MAX_ROWS_PER_RUN", 0):
        await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )

    calls = [call.args for call in classify.call_args_list]
    assert (["Example is basic."], "Example") in calls
    assert (["Other is excellent."], "Other") in calls


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_answers_naming_the_brand_only_in_links_are_marked_so_the_backlog_moves_past_them(settings) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")

    def seed() -> tuple[AEOCitationCheck, AEOCitationCheck]:
        with team_scope(team.pk):
            prompt = AEOPrompt.objects.create(
                team=team, prompt="best tool?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
            )
        older = _check(team, prompt, uuid.uuid4(), "Example is fast.")
        _age(older, 2)
        link_only = _check(team, prompt, uuid.uuid4(), "See [Example docs](https://example.com/docs).")
        return older, link_only

    older, link_only = await sync_to_async(seed)()
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.9, neutral=0.08, negative=0.02) for _ in texts]
    )

    # With one row per pass, the newest row is the link-only one. The first pass marks it, the second scores the next.
    with _aspect_model(classify), patch(f"{_MODULE}.MAX_ROWS_PER_RUN", 1):
        for _ in range(2):
            await ActivityEnvironment().run(classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id))

    def labels() -> dict[str, tuple]:
        with team_scope(team.pk):
            rows = AEOCitationCheck.objects.in_bulk([older.id, link_only.id])
        return {
            name: (
                rows[check.id].brand_sentiment,
                rows[check.id].brand_sentiment_sentences,
                rows[check.id].brand_sentiment_labeler,
            )
            for name, check in (("older", older), ("link_only", link_only))
        }

    labeled = await sync_to_async(labels)()
    assert labeled["link_only"] == (None, [], SENTIMENT_LABELER)
    assert labeled["older"][0] == "positive"


@pytest.mark.parametrize(
    "run_id, result, expected",
    [
        (None, {"scored": 3, "answers": 3, "brands_scored": 0}, True),
        (None, {"scored": 0, "answers": 0, "brands_scored": 5}, True),
        (None, {"scored": 0, "answers": 0, "brands_scored": 0}, False),
        (None, {"scored": 0, "answers": 4, "error": "model_unavailable"}, False),
        ("run", {"scored": 3, "answers": 3, "brands_scored": 2}, False),
    ],
)
def test_a_backlog_pass_goes_on_only_while_it_writes_scores(run_id, result, expected) -> None:
    assert backlog_continues(AEOBrandSentimentInputs(team_id=1, run_id=run_id), result) is expected


def _make_ineligible(team: Team, state: str) -> None:
    if state == "prompts_paused":
        with team_scope(team.pk):
            AEOPrompt.objects.filter(team=team).update(active=False)
    elif state == "org_pending_deletion":
        Organization.objects.filter(id=team.organization_id).update(is_pending_deletion=True)
    elif state == "ai_not_approved":
        Organization.objects.filter(id=team.organization_id).update(is_ai_data_processing_approved=False)


@pytest.mark.parametrize("from_run", [False, True])
@pytest.mark.parametrize("state", ["prompts_paused", "flag_off", "org_pending_deletion", "ai_not_approved"])
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_pass_for_a_team_that_lost_eligibility_scores_nothing_and_stops(
    settings, state: str, from_run: bool
) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")
    run_id, _ = await sync_to_async(_seed_run)(team)
    await sync_to_async(_make_ineligible)(team, state)
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.6, neutral=0.3, negative=0.1) for _ in texts]
    )

    def labels() -> list[tuple]:
        return list(
            AEOCitationCheck.objects.for_team(team.id)
            .order_by("id")
            .values_list("id", "brand_sentiment", "brand_sentiment_labeler")
        )

    before = await sync_to_async(labels)()
    inputs = AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id) if from_run else None)
    with _aspect_model(classify), patch(_TRACKING_FLAG, return_value=state != "flag_off"):
        result = await ActivityEnvironment().run(classify_aeo_brand_sentiment, inputs)

    classify.assert_not_called()
    assert await sync_to_async(labels)() == before
    assert not backlog_continues(inputs, result)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_passes_share_one_inference_budget_that_the_runs_own_answers_do_not_spend(settings) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")
    run_id, checks = await sync_to_async(_seed_run)(team)
    await sync_to_async(_check)(team, checks["praise"].prompt, uuid.uuid4(), "Example later.")
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.6, neutral=0.3, negative=0.1) for _ in texts]
    )

    def unscored() -> set[str | None]:
        return set(
            AEOCitationCheck.objects.for_team(team.id)
            .filter(brand_sentiment_labeler__isnull=True, own_domains_key=_CURRENT_KEY, names_brand=True)
            .values_list("answer_text", flat=True)
        )

    backlog = AEOBrandSentimentInputs(team_id=team.id)
    with (
        _aspect_model(classify),
        patch(f"{_MODULE}.INFERENCE_BUDGET", Budget(burst=2, per_hour=1)),
        patch(f"{_MODULE}.BRANDS_PER_WRITE", 1),
    ):
        run_result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )
        backlog_result = await ActivityEnvironment().run(classify_aeo_brand_sentiment, backlog)

    # The run's two answers are free, the budget covers two of the three backlog answers, and the next pass
    # stops without reading or continuing.
    assert run_result["scored"] == 4
    assert len(await sync_to_async(unscored)()) == 1
    assert backlog_result["scored"] == 0
    assert not backlog_continues(backlog, backlog_result)
    assert classify.call_count == 4


_SHADOW = "products.aeo.backend.sentiment_shadow"


def _approve_ai_data_processing(team: Team, approved: bool) -> None:
    Organization.objects.filter(id=team.organization_id).update(is_ai_data_processing_approved=approved)


def _fake_aspect(sentences: list[str], aspect: str) -> list[dict[str, float]]:
    # Praise of the own brand, criticism of the competitor: the labels must not swap between brands.
    if aspect == "Example":
        return [{"positive": 0.9, "neutral": 0.08, "negative": 0.02} for _ in sentences]
    return [{"positive": 0.02, "neutral": 0.01, "negative": 0.97} for _ in sentences]


def _fake_decide(request: DecisionRequest, timeout_seconds: float | None = None) -> DecisionResult:
    assert isinstance(request.state, dict)
    brands = request.state["brand"]
    assert isinstance(brands, dict)
    answers: dict[str, DecisionAnswer] = {}
    for key, brand in brands.items():
        probabilities = (
            {"positive": 0.8, "mixed": 0.1, "neutral": 0.08, "negative": 0.02}
            if brand == "Example"
            else {"positive": 0.1, "mixed": 0.3, "neutral": 0.3, "negative": 0.3}
        )
        choice = max(probabilities, key=probabilities.__getitem__)
        answers[key] = ChoiceAnswer(choice=choice, confidence=probabilities[choice], probabilities=probabilities)
    return DecisionResult(model="posthog/hogference/jeeves-0.1", answers=answers, input_tokens=10)


@pytest.mark.parametrize(
    "flag,expected_events",
    [
        pytest.param(True, 1, id="flag_on"),
        pytest.param(None, 0, id="flag_off"),
    ],
)
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_shadow_labelers_record_one_event_per_scored_answer(flag: bool | None, expected_events: int) -> None:
    team = await sync_to_async(_team)()
    run_id, recent, _ = await sync_to_async(_seed_competitor_answers)(team)
    classify = MagicMock(side_effect=_fake_aspect)
    capture = MagicMock()

    with (
        _aspect_model(classify),
        patch(f"{_SHADOW}.get_feature_flag_or_none", return_value=flag),
        patch(f"{_SHADOW}.ml_inference.decide_when_available", side_effect=_fake_decide),
        patch(f"{_SHADOW}.capture_internal", capture),
    ):
        result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )

    assert result == {"scored": 1, "answers": 1, "brands_scored": 1}
    # The shadow's aspect label comes from the live pass's probabilities, so the model runs once per mention.
    assert classify.call_count == 2
    assert capture.call_count == expected_events
    if not expected_events:
        return
    event = capture.call_args.kwargs
    assert (event["event_name"], event["process_person_profile"]) == ("aeo sentiment shadow", False)
    properties = event["properties"]
    assert (properties["aeo_check_id"], properties["aeo_run_id"], properties["aeo_engine"]) == (
        str(recent.id),
        str(run_id),
        "exa-answer",
    )
    assert [
        (brand["brand"], brand["kind"], brand["live"], brand["aspect"], brand["jev"])
        for brand in properties["aeo_brands"]
    ] == [
        ("Example", "own", "positive", "positive", "positive"),
        ("Rival", "competitor", "negative", "negative", "mixed"),
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_shadow_labeler_failures_leave_the_live_scores_intact(settings) -> None:
    team = await sync_to_async(_team)()
    run_id, recent, _ = await sync_to_async(_seed_competitor_answers)(team)
    await sync_to_async(_approve_ai_data_processing)(team, True)
    classify = MagicMock(
        side_effect=[
            [_result(positive=0.9, neutral=0.08, negative=0.02)],
            [_result(positive=0.02, neutral=0.01, negative=0.97)],
        ]
    )

    with (
        _aspect_model(classify),
        patch(f"{_SHADOW}.get_feature_flag_or_none", return_value=True),
        patch(f"{_SHADOW}.ml_inference.decide_when_available", side_effect=TimeoutError()),
        patch(f"{_SHADOW}.capture_internal", side_effect=ConnectionError()),
    ):
        result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )

    assert result == {"scored": 1, "answers": 1, "brands_scored": 1}

    def live_labels() -> tuple[str | None, str | None]:
        with team_scope(team.pk):
            own = AEOCitationCheck.objects.values_list("brand_sentiment", flat=True).get(id=recent.id)
            rival = AEOCheckBrand.objects.values_list("sentiment", flat=True).get(
                citation_check_id=recent.id, brand__domain="rival.io"
            )
        return own, rival

    assert await sync_to_async(live_labels)() == ("positive", "negative")


@pytest.mark.parametrize(
    "answer, expected",
    [
        pytest.param("Example is fast. Later, EXAMPLE is cheap.", "Example", id="one_own_brand"),
        pytest.param("Example is fast. Sample is slow.", "", id="two_own_brands"),
        pytest.param("Example and Sample both work.", "", id="two_own_brands_in_one_sentence"),
    ],
)
def test_shadow_labels_only_answers_that_name_one_own_brand(answer: str, expected: str) -> None:
    domains = ["example.com", "sample.org"]

    assert _shadow_brand(brand_sentences(answer, domains), brand_pattern(domains)) == expected


def test_aspect_model_refuses_to_load_a_tampered_model_onnx(tmp_path) -> None:
    model_dir = bake(tmp_path / "aspect")
    (model_dir / "model.onnx").write_bytes(b"crafted graph")

    with (
        patch.object(aspect_model, "ASPECT_MODEL_CACHE", model_dir),
        patch.dict(aspect_model._cache, clear=True),
    ):
        with pytest.raises(ModelIntegrityError, match="model.onnx"):
            aspect_model.load()


@pytest.mark.parametrize("stuck", ["_check_details", "_capture"])
@pytest.mark.asyncio
async def test_shadow_recording_returns_at_its_deadline_while_the_executor_is_busy(stuck: str) -> None:
    released = threading.Event()

    def blocked(*args: object) -> None:
        released.wait(timeout=5)

    mention = ShadowMention(
        check_id="check",
        brand="Rival",
        kind="competitor",
        sentences=("Rival is slow.",),
        live_label="negative",
        live_score=0.8,
    )
    try:
        with (
            patch(f"{_SHADOW}.CAPTURE_GRACE_SECONDS", 0.1),
            patch(f"{_SHADOW}._check_details", return_value={}),
            patch(f"{_SHADOW}._capture", return_value=1),
            patch(f"{_SHADOW}.{stuck}", side_effect=blocked),
        ):
            # The labelers are past their deadline, so only the metadata read and the capture are left to wait on.
            captured = await asyncio.wait_for(
                sentiment_shadow.record(1, [mention], deadline=time.monotonic()), timeout=2
            )
    finally:
        released.set()

    assert captured == 0


@pytest.mark.asyncio
async def test_jev_shadow_returns_at_its_deadline_while_the_request_is_still_running() -> None:
    released = threading.Event()

    def stuck_decide(request: DecisionRequest, timeout_seconds: float | None = None) -> DecisionResult:
        released.wait(timeout=5)
        return _fake_decide(request, timeout_seconds)

    mention = ShadowMention(
        check_id="check",
        brand="Rival",
        kind="competitor",
        sentences=("Rival is great.",),
        live_label="positive",
        live_score=0.9,
    )
    try:
        with patch(f"{_SHADOW}.ml_inference.decide_when_available", side_effect=stuck_decide):
            labels = await _jev_labels(1, [mention], "trace", deadline=time.monotonic() + 0.05)
    finally:
        released.set()

    assert [(label.label, label.error) for label in labels] == [(None, "TimeoutError")]


@pytest.mark.asyncio
async def test_jev_shadow_reads_every_scored_sentence_of_a_long_mention() -> None:
    request_texts: list[dict] = []

    def recording_decide(request: DecisionRequest, timeout_seconds: float | None = None) -> DecisionResult:
        assert isinstance(request.state, dict) and isinstance(request.state["text"], dict)
        request_texts.append(request.state["text"])
        return _fake_decide(request, timeout_seconds)

    def mention(check_id: str, *sentences: str) -> ShadowMention:
        return ShadowMention(
            check_id=check_id,
            brand="Rival",
            kind="competitor",
            sentences=sentences,
            live_label="negative",
            live_score=0.8,
        )

    late_evidence = "Reviewers say Rival loses data after every update."
    mentions = [
        mention("short", "Rival is listed."),
        mention("long", "Rival offers dashboards. " * 20, late_evidence),
        mention("longest", "Rival supports exports. " * 250),
        mention("after", "Rival is listed again."),
    ]
    with patch(f"{_SHADOW}.ml_inference.decide_when_available", side_effect=recording_decide):
        labels = await _jev_labels(1, mentions, "trace", deadline=time.monotonic() + 5)

    assert late_evidence in request_texts[0]["i1"]
    # A mention past the request's text budget goes alone, so the requests stay small.
    assert [len(texts) for texts in request_texts] == [2, 1, 1]
    assert [label.error for label in labels] == [None] * len(mentions)


def _seed_an_unscorable_row_before_a_scorable_one(team: Team) -> tuple[AEOCitationCheck, AEOCitationCheck]:
    _, recent, _ = _seed_competitor_answers(team)
    with team_scope(team.pk):
        prompt = AEOPrompt.objects.get(team=team)
    blocked = _check(team, prompt, uuid.uuid4(), "Rival is fine.")
    _age(recent, 2)
    store_what_the_runner_stores(blocked.id)
    # A stored mention whose offset no longer reads as its surface has no sentence to score.
    with team_scope(team.pk):
        AEOCheckBrand.objects.filter(team=team, citation_check=blocked).update(
            mentions=[{"surface": "Rival", "kind": "name", "start": 40}]
        )
    return blocked, recent


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_unscorable_brand_rows_are_marked_so_the_backlog_moves_past_them(settings) -> None:
    team = await sync_to_async(_team)()
    blocked, recent = await sync_to_async(_seed_an_unscorable_row_before_a_scorable_one)(team)
    classify = MagicMock(return_value=[_result(positive=0.01, neutral=0.02, negative=0.97)])

    def rival_sentiments() -> dict[str, str | None]:
        with team_scope(team.pk):
            rows = AEOCheckBrand.objects.filter(
                team=team, brand__domain="rival.io", citation_check__in=[blocked, recent]
            )
            return {
                ("blocked" if row.citation_check_id == blocked.id else "recent"): row.sentiment
                for row in rows.only("citation_check_id", "sentiment")
            }

    # With one row per pass, the newest row is the unscorable one. The first pass marks it, the second scores the next.
    with (
        _aspect_model(classify),
        patch(f"{_MODULE}.MAX_ROWS_PER_RUN", 1),
    ):
        for _ in range(2):
            await ActivityEnvironment().run(classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id))

    assert await sync_to_async(rival_sentiments)() == {"blocked": UNSCORABLE, "recent": "negative"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_pass_without_a_run_scores_the_whole_recent_backlog(settings) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")
    _, checks = await sync_to_async(_seed_run)(team)
    await sync_to_async(_age)(checks["other_run"], 10)
    await sync_to_async(_age)(checks["too_old"], 31)
    # Scored before the sentences were stored: it has a label and no sentences.
    label_only = await sync_to_async(_check)(
        team,
        checks["praise"].prompt,
        uuid.uuid4(),
        "Example before sentences.",
        brand_sentiment="negative",
        brand_sentiment_score=0.7,
    )
    await sync_to_async(_age)(label_only, 20)
    old_labeler = await sync_to_async(_check)(
        team,
        checks["praise"].prompt,
        uuid.uuid4(),
        "Example by an older labeler.",
        brand_sentiment="negative",
        brand_sentiment_score=0.7,
        brand_sentiment_sentences=[{"start": 0, "end": 28, "label": "negative", "score": 0.7}],
        brand_sentiment_labeler="older",
    )
    await sync_to_async(_age)(old_labeler, 25)
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.6, neutral=0.3, negative=0.1) for _ in texts]
    )

    with _aspect_model(classify):
        result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=None)
        )

    assert result == {"scored": 5, "answers": 5, "brands_scored": 0}
    # Newest first: the run's answers, then the older backlog.
    assert [sentence for call in classify.call_args_list for sentence in call.args[0]] == [
        "Example is slow.",
        "Still, Example is cheap.",
        "Example is fast.",
        "Example elsewhere.",
        "Example before sentences.",
        "Example by an older labeler.",
    ]

    def rescored(check: AEOCitationCheck) -> tuple:
        return (
            AEOCitationCheck.objects.for_team(team.id)
            .values_list("brand_sentiment", "brand_sentiment_sentences", "brand_sentiment_labeler")
            .get(id=check.id)
        )

    assert await sync_to_async(rescored)(label_only) == (
        "positive",
        [{"start": 0, "end": 25, "label": "positive", "score": 0.6}],
        SENTIMENT_LABELER,
    )
    assert await sync_to_async(rescored)(old_labeler) == (
        "positive",
        [{"start": 0, "end": 28, "label": "positive", "score": 0.6}],
        SENTIMENT_LABELER,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_pass_that_runs_out_of_time_keeps_the_scores_it_finished_and_reads_no_further(settings) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")
    _, checks = await sync_to_async(_seed_run)(team)
    await sync_to_async(_age)(checks["other_run"], 10)
    await sync_to_async(_age)(checks["too_old"], 31)
    await sync_to_async(_add_rival_rows)(team, [checks["praise"], checks["no_brand"]])
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.6, neutral=0.3, negative=0.1) for _ in texts]
    )

    with (
        _aspect_model(classify),
        patch(f"{_MODULE}.SCORING_BUDGET", dt.timedelta(0)),
        patch(f"{_MODULE}.ANSWERS_PER_PAGE", 1),
        patch(f"{_MODULE}.brand_sentences", wraps=brand_sentences) as parsed_answers,
        patch(f"{_MODULE}.mention_sentences", wraps=mention_sentences) as parsed_brand_rows,
    ):
        result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=None)
        )

    assert result == {"scored": 1, "answers": 1, "brands_scored": 0}
    # Answers can be long, so the pass parses only the page it scored, not every answer it picked.
    assert parsed_answers.call_count == 1
    assert parsed_brand_rows.call_count == 0

    def labels() -> dict[str, str | None]:
        with team_scope(team.pk):
            rows = AEOCitationCheck.objects.in_bulk([checks[name].id for name in ("other_run", "two_sentences")])
        return {name: rows[checks[name].id].brand_sentiment for name in ("other_run", "two_sentences")}

    # Newest first: the run's newest answer is scored, and the older one waits for the next pass.
    assert await sync_to_async(labels)() == {"other_run": None, "two_sentences": "positive"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_pass_out_of_time_classifies_no_further_brand_of_the_page_it_is_on(settings) -> None:
    team = await sync_to_async(_team)()

    def seed() -> list[AEOCitationCheck]:
        with team_scope(team.pk):
            prompt = AEOPrompt.objects.create(
                team=team, prompt="best tool?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
            )
        checks = [_check(team, prompt, uuid.uuid4(), text) for text in ("Rival is slow.", "Rival is fine.")]
        _add_rival_rows(team, checks)
        return checks

    checks = await sync_to_async(seed)()
    classify = MagicMock(
        side_effect=lambda texts, aspect: [_result(positive=0.01, neutral=0.02, negative=0.97) for _ in texts]
    )

    # Both rows fit on one page. The first is always scored, and the deadline has passed by the second.
    with _aspect_model(classify), patch(f"{_MODULE}.SCORING_BUDGET", dt.timedelta(0)):
        result = await ActivityEnvironment().run(classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id))

    def sentiments() -> list[str | None]:
        with team_scope(team.pk):
            rows = AEOCheckBrand.objects.filter(team=team, citation_check__in=checks)
            return sorted(rows.values_list("sentiment", flat=True), key=lambda label: label or "")

    assert result["brands_scored"] == 1
    assert classify.call_count == 1
    assert await sync_to_async(sentiments)() == [None, "negative"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_activity_drops_scores_of_checks_re_keyed_while_the_model_ran(settings) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")
    run_id, checks = await sync_to_async(_seed_run)(team)
    re_keyed = checks["praise"]

    def reconcile_meanwhile(texts: list[str], aspect: str) -> list[dict[str, float]]:
        with team_scope(team.pk):
            AEOCitationCheck.objects.filter(id=re_keyed.id).update(own_domains_key=own_domains_key(["new.com"]))
        return [_result(positive=0.9, neutral=0.08, negative=0.02) for _ in texts]

    with _aspect_model(reconcile_meanwhile):
        result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )

    assert result["scored"] == result["answers"] - 1
    scored = await sync_to_async(
        lambda: AEOCitationCheck.objects.for_team(team.id).values_list("brand_sentiment", flat=True).get(id=re_keyed.id)
    )()
    assert scored is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ImportError("No module named 'onnxruntime'"),
        FileNotFoundError("model.onnx"),
        ModelIntegrityError("SHA256 mismatch for model.onnx"),
    ],
)
async def test_activity_leaves_rows_unscored_when_the_model_is_unavailable(settings, error: Exception) -> None:
    team = await sync_to_async(_team)()
    await sync_to_async(create_own_brand)(team, "example.com")
    run_id, checks = await sync_to_async(_seed_run)(team)

    with _aspect_model(MagicMock(side_effect=error)):
        result = await ActivityEnvironment().run(
            classify_aeo_brand_sentiment, AEOBrandSentimentInputs(team_id=team.id, run_id=str(run_id))
        )

    assert result == {"scored": 0, "answers": 4, "error": "model_unavailable"}
    unscored = await sync_to_async(
        lambda: AEOCitationCheck.objects.for_team(team.id).filter(brand_sentiment__isnull=True).count()
    )()
    assert unscored == len(checks) - 1


class _StubEngine:
    name = "stub-engine"
    model = "stub"
    mode = CheckMode.WEB_SEARCH

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        return CitationCheck(engine=self.name, model=self.model, answer_text="Example is fine.")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "record, expected_starts",
    [(True, 1), (False, 0)],
    ids=["recording", "dry_run"],
)
def test_runner_starts_the_sentiment_workflow_only_when_recording(settings, record: bool, expected_starts: int) -> None:
    team = _team()
    create_own_brand(team, "example.com")
    upsert_prompts(team, [PromptCandidate(text="q?", source="imported")])

    with patch(f"{_MODULE}.sync_connect") as connect, patch(f"{_MODULE}.asyncio.run") as run:
        summary, _ = run_citation_checks(team, engines=[_StubEngine()], record=record)

    assert summary.rows_written == (1 if record else 0)
    assert run.call_count == expected_starts
    if expected_starts:
        start = connect.return_value.start_workflow
        start.assert_called_once()
        assert start.call_args.kwargs["id"] == f"aeo-brand-sentiment-{team.id}-{summary.run_id}"
        assert start.call_args.kwargs["task_queue"] == settings.AEO_TASK_QUEUE
