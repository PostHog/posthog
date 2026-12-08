import pytest

from products.aeo.backend.brand import brand_names, brand_regex
from products.aeo.backend.sentiment import (
    MAX_BRAND_SENTENCES,
    MAX_SENTENCE_CHARS,
    AnswerSentiment,
    BrandSentence,
    MentionSpan,
    SentenceSentiment,
    aggregate_sentiment,
    brand_sentences,
    mention_sentences,
    sentence_sentiment,
)

TARGET = ["docs.example.co.uk", "Example.com"]


@pytest.mark.parametrize(
    "domains, names, regex",
    [
        (TARGET, ("example",), r"\m(example)\M"),
        (["posthog.com", "rival.io"], ("posthog", "rival"), r"\m(posthog|rival)\M"),
        ([], (), None),
        (["", "example.com"], ("example",), r"\m(example)\M"),
    ],
)
def test_brand_names_come_from_the_registrable_domain(domains: list[str], names: tuple[str, ...], regex: str | None):
    assert brand_names(domains) == names
    assert brand_regex(domains) == regex


@pytest.mark.parametrize(
    "answer, expected",
    [
        (
            "Example is fast. Rival is cheaper! Pick Example if you self-host?",
            ["Example is fast.", "Pick Example if you self-host?"],
        ),
        ("EXAMPLE works\nRival too\nexample's docs help", ["EXAMPLE works", "example's docs help"]),
        ("\U0001f680 Rival first\n  - Example is second.  \n", ["- Example is second."]),
        ("A counterexample: nothing here. Examples abound.", []),
        # A brand named only in a citation link's title or URL is the engine pointing at a page.
        (
            "- Rival is cheaper [Example vs Rival](https://rival.io/compare?a=(b)).\nSee https://example.com/x.\nExample is fast.",
            ["Example is fast."],
        ),
        # A heading that names the brand makes its section the brand's, nested headings included, until the
        # next heading of the same level.
        (
            "## Example\n- Fast setup.\n### Pricing\nFree tier.\n## Rival\n- Weak on mobile.",
            ["## Example", "- Fast setup.", "### Pricing", "Free tier."],
        ),
        (
            "**Example strengths:**\n- Free tier.\n**Rival strengths:**\n- Cheap.",
            ["**Example strengths:**", "- Free tier."],
        ),
        # A comparison title covers every brand it names, so its section is not the brand's.
        ("# Example vs Rival\nRival is cheap.\nExample is fast.", ["# Example vs Rival", "Example is fast."]),
        ("", []),
        (None, []),
    ],
)
def test_brand_sentences_keep_only_sentences_about_the_brand(answer: str | None, expected: list[str]):
    sentences = brand_sentences(answer, TARGET)
    assert [sentence.text for sentence in sentences] == expected
    assert [(answer or "")[sentence.start : sentence.end] for sentence in sentences] == expected


def test_brand_sentences_are_bounded():
    answer = " ".join(f"Example point {index}." for index in range(MAX_BRAND_SENTENCES + 5)) + " Example " + "x" * 2000
    sentences = brand_sentences(answer, TARGET)
    assert len(sentences) == MAX_BRAND_SENTENCES
    assert all(len(sentence.text) <= MAX_SENTENCE_CHARS for sentence in sentences)
    assert answer[sentences[-1].start : sentences[-1].end] == f"Example point {MAX_BRAND_SENTENCES - 1}."
    assert brand_sentences("Example is fine.", []) == []


@pytest.mark.parametrize(
    "probabilities, expected",
    [
        ([], None),
        ([{"positive": 0.9, "neutral": 0.08, "negative": 0.02}], AnswerSentiment(label="positive", score=0.9)),
        # One positive sentence among descriptive ones is enough; the score is the strongest positive sentence.
        (
            [
                {"positive": 0.05, "neutral": 0.9, "negative": 0.05},
                {"positive": 0.4, "neutral": 0.55, "negative": 0.05},
            ],
            AnswerSentiment(label="positive", score=0.4),
        ),
        # Negative needs a confident sentence: a plain fact about a limit stays neutral.
        (
            [{"positive": 0.02, "neutral": 0.08, "negative": 0.9}, {"positive": 0.1, "neutral": 0.8, "negative": 0.1}],
            AnswerSentiment(label="neutral", score=0.44),
        ),
        ([{"positive": 0.01, "neutral": 0.02, "negative": 0.97}], AnswerSentiment(label="negative", score=0.97)),
        # Recommended with a caveat is mixed, stored as positive.
        (
            [
                {"positive": 0.8, "neutral": 0.15, "negative": 0.05},
                {"positive": 0.01, "neutral": 0.02, "negative": 0.97},
            ],
            AnswerSentiment(label="positive", score=0.8),
        ),
    ],
)
def test_aggregate_sentiment_labels_the_answer_by_its_strongest_sentences(
    probabilities: list[dict[str, float]], expected
):
    assert aggregate_sentiment(probabilities) == expected


@pytest.mark.parametrize(
    "probabilities, label, score",
    [
        ({"positive": 0.01, "neutral": 0.02, "negative": 0.97}, "negative", 0.97),
        ({"positive": 0.05, "neutral": 0.15, "negative": 0.8}, "neutral", 0.15),
        ({"positive": 0.4, "neutral": 0.55, "negative": 0.05}, "positive", 0.4),
    ],
)
def test_sentence_sentiment_keeps_the_span_and_labels_with_the_answer_thresholds(
    probabilities: dict[str, float], label: str, score: float
):
    sentence = BrandSentence(start=4, end=20, text="Example is fine.")
    assert sentence_sentiment(sentence, probabilities) == SentenceSentiment(start=4, end=20, label=label, score=score)


def _spans(answer: str, *surfaces: str) -> list[MentionSpan]:
    return [MentionSpan(start=answer.index(surface), end=answer.index(surface) + len(surface)) for surface in surfaces]


@pytest.mark.parametrize(
    "answer, surfaces, expected",
    [
        # Punctuation inside or at the end of a name is not a sentence break.
        (
            "For boots, Dr. Martens is the classic pick. Rival is cheaper.",
            ["Dr. Martens"],
            ["For boots, Dr. Martens is the classic pick."],
        ),
        ("Yahoo! is excellent for news. Rival is not.", ["Yahoo!"], ["Yahoo! is excellent for news."]),
        ("Rival leads [Acme vs Rival](https://rival.io/a).\nRival is cheap.", ["Acme"], []),
        (
            "### Acme\n- Cheap.\n- Slow support.\n### Rival\n- Fast.",
            ["Acme"],
            ["### Acme", "- Cheap.", "- Slow support."],
        ),
        ("Use U.S. Bank. Or J. Crew? Neither.", ["U.S. Bank", "J. Crew"], ["Use U.S. Bank.", "Or J. Crew?"]),
        ("Rival leads.\nAcme follows. Acme is cheap.", ["Acme"], ["Acme follows."]),
        ("No mention here.", [], []),
    ],
)
def test_mention_sentences_keep_each_stored_mention_in_its_sentence(
    answer: str, surfaces: list[str], expected: list[str]
):
    assert [sentence.text for sentence in mention_sentences(answer, _spans(answer, *surfaces))] == expected
