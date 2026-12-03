import numpy as np
import pandas as pd

from posthog.dataclasses import frozen

from ._bertrend import _merge_models

MATCH_THRESHOLD = 0.90


@frozen
class DailyGroup:
    center: np.ndarray
    members: list[str]
    examples: list[str]
    title: str


def describe_groups(ids: list[str], titles: list[str], normalized: np.ndarray, labels: np.ndarray) -> list[DailyGroup]:
    groups = []
    for label in sorted(set(labels) - {-1}):
        indices = np.flatnonzero(labels == label)
        center = normalized[indices].mean(axis=0)
        nearest = indices[np.argsort(-(normalized[indices] @ center), kind="stable")[:3]]
        groups.append(
            DailyGroup(
                center=center,
                members=[ids[i] for i in indices],
                examples=[ids[i] for i in nearest],
                title=titles[nearest[0]],
            )
        )
    return groups


def _topics(numbers: list[int], centers: list[np.ndarray]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Topic": number,
                "Embedding": center,
                "Count": 1,
                "Document_Count": 1,
                "Documents": [number],
                "Sources": [],
                "URLs": [number],
                "Representation": [],
            }
            for number, center in zip(numbers, centers, strict=True)
        ]
    )


def match_groups(anchors: dict[int, np.ndarray], groups: list[DailyGroup], day: str, next_number: int) -> list[int]:
    """Return stable topic numbers in the same order as the day's groups."""
    if not groups or not anchors:
        return list(range(next_number, next_number + len(groups)))
    existing = sorted(anchors)
    today = _topics(list(range(len(groups))), [g.center for g in groups])
    _, continued, created = _merge_models(
        _topics(existing, [anchors[k] for k in existing]), today, MATCH_THRESHOLD, pd.Timestamp(day)
    )
    matches = {int(row.Topic2): int(row.Topic1) for row in continued.itertuples()}
    matches.update({int(row.URLs[0]): next_number + i for i, row in enumerate(created.itertuples())})
    return [matches[k] for k in range(len(groups))]
