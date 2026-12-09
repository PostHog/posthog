from datetime import UTC, datetime

from django.test import SimpleTestCase

import numpy as np

from products.semantic_autocapture.backend.facade.contracts import InteractionSignature, SignatureInterpretation
from products.semantic_autocapture.backend.logic import clustering

CLICKED_AT = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
AXES = {"replay": (1.0, 0.0, 0.0), "dashboard": (0.0, 1.0, 0.0), "login": (0.0, 0.0, 1.0)}


def _fake_embedder(text: str) -> list[float]:
    """Points near one of three axes, picked by a keyword, nudged by the text length so no two are equal."""
    if "unembeddable" in text:
        raise RuntimeError("worker down")
    axis = next(vector for keyword, vector in AXES.items() if keyword in text)
    nudge = (len(text) % 7) * 0.01
    return [component + nudge for component in axis]


def _signature(clicks: int) -> InteractionSignature:
    return InteractionSignature(
        path="/",
        event_type="click",
        target_tag="button",
        label="",
        data_attr="",
        ancestor="",
        href="",
        clicks=clicks,
        people=1,
        first_seen=CLICKED_AT,
        last_seen=CLICKED_AT,
        sample_chain="",
        sample_url="",
    )


def _interpretation(intent: str, event_name: str) -> SignatureInterpretation:
    return SignatureInterpretation(
        sentence=f"Click button for {intent}", intent=intent, event_name=event_name, nameable=True
    )


class TestClusterSignatures(SimpleTestCase):
    def test_same_meaning_clusters_together_while_unnamed_and_failed_signatures_stay_out(self) -> None:
        signatures = [_signature(clicks) for clicks in (500, 50, 300, 10, 100, 900)]
        interpretations = [
            _interpretation("Skip forward in a replay", "replay_skipped_forward"),
            _interpretation("Open the dashboard", "dashboard_opened"),
            _interpretation("Seek in a replay", "replay_seeked"),
            _interpretation("unembeddable login field", "login_email_entered"),
            _interpretation("Go to dashboards", "dashboards_opened"),
            SignatureInterpretation(sentence="Click div on page /replay", intent="", event_name="", nameable=False),
        ]

        clusters = clustering.cluster_signatures(
            signatures, interpretations, embedder=_fake_embedder, distance_threshold=0.2
        )

        assert [cluster.members for cluster in clusters] == [[0, 2], [4, 1]]
        assert clusters[0].clicks == 800 and clusters[0].representative in (0, 2)
        assert clusters[1].event_names == ["dashboards_opened", "dashboard_opened"]

    def test_embed_texts_requests_each_distinct_text_once_and_drops_every_position_of_a_failed_text(self) -> None:
        requested: list[str] = []

        def recording_embedder(text: str) -> list[float]:
            requested.append(text)
            return _fake_embedder(text)

        texts = [
            "replay seek",
            "dashboard open",
            "replay seek",
            "unembeddable login",
            "dashboard open",
            "unembeddable login",
        ]

        matrix, rows = clustering.embed_texts(texts, recording_embedder)

        assert sorted(requested) == sorted({clustering.EMBEDDING_PREFIX + text for text in texts})
        assert rows == [0, 1, 2, 4]
        np.testing.assert_allclose(
            matrix, [_fake_embedder(clustering.EMBEDDING_PREFIX + texts[row]) for row in rows], rtol=1e-6
        )

    def test_sentence_variant_embeds_the_evidence_and_unnamed_signatures_always_do(self) -> None:
        signature = _signature(1)
        named = _interpretation("Skip forward in a replay", "replay_skipped_forward")
        unnamed = SignatureInterpretation(sentence="Click div on page /x", intent="", event_name="", nameable=False)

        assert (
            clustering.embedding_text(signature, named, "intent") == "Skip forward in a replay (replay skipped forward)"
        )
        assert clustering.embedding_text(signature, named, "sentence") == named.sentence
        assert clustering.embedding_text(signature, unnamed, "intent") == unnamed.sentence
