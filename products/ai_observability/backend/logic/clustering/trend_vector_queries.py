from datetime import UTC, date, datetime, time

import numpy as np

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import Feature, Product, tags_context

from ...models.cluster_trends import ClusterTrend

_VECTOR_SOCKET_TIMEOUT_SECONDS = 60


def load_vectors(team_id: int, trends: list[ClusterTrend]) -> dict[int, np.ndarray]:
    if not trends:
        return {}
    numbers = {str(trend.pk): trend.number for trend in trends}
    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.QUERY, team_id=team_id):
        rows = sync_execute(
            """
            SELECT document_id, argMax(embedding, inserted_at)
            FROM distributed_posthog_document_embeddings_text_embedding_3_large_3072
            WHERE team_id = %(team)s AND toDate(timestamp) IN %(dates)s
              AND product = 'llm-analytics' AND document_type = 'cluster_trend_anchor'
              AND document_id IN %(ids)s
            GROUP BY document_id
            """,
            {"team": team_id, "dates": tuple({t.vector_date for t in trends}), "ids": tuple(numbers)},
            team_id=team_id,
            workload=Workload.OFFLINE,
            send_receive_timeout=_VECTOR_SOCKET_TIMEOUT_SECONDS,
        )
    if len(rows) != len(numbers):
        raise RuntimeError("Missing a founding vector for an active cluster trend")
    return {numbers[key]: np.asarray(vector) for key, vector in rows}


def store_vectors(team_id: int, stored_on: date, vectors: dict[str, np.ndarray]) -> None:
    if not vectors:
        return
    timestamp = datetime.combine(stored_on, time.min, tzinfo=UTC)
    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.QUERY, team_id=team_id):
        sync_execute(
            """
            INSERT INTO writable_posthog_document_embeddings_text_embedding_3_large_3072
                (team_id, document_id, product, document_type, rendering, timestamp, inserted_at, embedding) VALUES
            """,
            [
                (
                    team_id,
                    key,
                    "llm-analytics",
                    "cluster_trend_anchor",
                    "mean",
                    timestamp,
                    timestamp,
                    vector.tolist(),
                )
                for key, vector in vectors.items()
            ],
            settings={"insert_distributed_sync": 1},
            team_id=team_id,
            workload=Workload.OFFLINE,
            send_receive_timeout=_VECTOR_SOCKET_TIMEOUT_SECONDS,
        )
