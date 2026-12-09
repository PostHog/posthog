"""BERTrend 0.4.28, bertrend/BERTrend.py at d34d5a7bb26938ac87876e806ea3a7b0d5a4bbb4.

Copyright (c) 2024-2026 RTE. SPDX-License-Identifier: MPL-2.0.
This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
If a copy of the MPL was not distributed with this file, obtain one at https://mozilla.org/MPL/2.0/.
Upstream source: https://github.com/rte-france/BERTrend
The local adapter names the three output frames.
"""

import numpy as np
import pandas as pd
from sklearn.metrics.pairwise import cosine_similarity

from posthog.dataclasses import frozen


@frozen
class MergedTopics:
    merged: pd.DataFrame
    history: pd.DataFrame
    new_topics: pd.DataFrame


# fmt: off
def _merge_models(
    df1: pd.DataFrame, df2: pd.DataFrame, min_similarity: float, timestamp: pd.Timestamp
) -> MergedTopics:
    """
    Merge two topic model dataframes based on topic similarity.

    Parameters
    ----------
    df1 : pd.DataFrame
        First topic model dataframe (existing topics).
    df2 : pd.DataFrame
        Second topic model dataframe (new topics).
    min_similarity : float
        Minimum cosine similarity threshold for merging topics.
    timestamp : pd.Timestamp
        Timestamp associated with the merge operation.

    Returns
    -------
    MergedTopics
        - merged : pd.DataFrame
            DataFrame with merged topics.
        - history : pd.DataFrame
            DataFrame containing the history of merged topics.
        - new_topics : pd.DataFrame
            DataFrame containing new topics that weren't merged.

    Notes
    -----
    This function computes cosine similarities between topic embeddings and merges
    topics that exceed the minimum similarity threshold. Topics that don't meet the
    threshold are added as new topics.
    """
    merged_df = df1.copy()
    merge_history: list[dict[str, object]] = []

    embeddings1 = np.stack(df1["Embedding"].values)
    embeddings2 = np.stack(df2["Embedding"].values)

    similarities = cosine_similarity(embeddings1, embeddings2)
    max_similarities = np.max(similarities, axis=0)
    max_similar_topics = df1["Topic"].values[np.argmax(similarities, axis=0)]

    new_topics_mask = max_similarities < min_similarity
    new_topics_data = df2[new_topics_mask].copy()
    new_topics_data["Topic"] = np.arange(
        merged_df["Topic"].max() + 1,
        merged_df["Topic"].max() + 1 + len(new_topics_data),
    )
    new_topics_data["Timestamp"] = timestamp

    merged_df = pd.concat([merged_df, new_topics_data], ignore_index=True)
    new_topics = new_topics_data.copy()

    merge_topics_mask = max_similarities >= min_similarity
    merge_topics_data = df2[merge_topics_mask]

    for max_similar_topic, group in merge_topics_data.groupby(
        max_similar_topics[merge_topics_mask]
    ):
        similar_row = df1[df1["Topic"] == max_similar_topic].iloc[0]
        index = merged_df[merged_df["Topic"] == max_similar_topic].index[0]

        merged_df.at[index, "Count"] += group["Count"].sum()
        merged_df.at[index, "Document_Count"] += group["Document_Count"].sum()

        # Update the 'Documents' field with only the new documents from the current timestamp
        new_documents = [doc for docs in group["Documents"] for doc in docs]
        merged_df.at[index, "Documents"] = similar_row["Documents"] + [
            (timestamp, new_documents)
        ]

        merged_df.at[index, "Sources"] += [
            source for sources in group["Sources"] for source in sources
        ]
        merged_df.at[index, "URLs"] += [url for urls in group["URLs"] for url in urls]

        merge_history.extend(
            {
                "Timestamp": timestamp,
                "Topic1": max_similar_topic,
                "Topic2": row["Topic"],
                "Representation1": similar_row["Representation"],
                "Representation2": row["Representation"],
                "Embedding1": similar_row["Embedding"],
                "Embedding2": row["Embedding"],
                "Similarity": max_similarities[row["Topic"]],
                "Count1": len(similar_row["Documents"]),
                "Count2": len(row["Documents"]),
                "Document_Count1": similar_row["Document_Count"],
                "Document_Count2": row["Document_Count"],
                "Documents1": similar_row["Documents"],
                "Documents2": row["Documents"],
                "Source1": similar_row["Sources"],
                "Source2": row["Sources"],
                "URLs1": similar_row["URLs"],
                "URLs2": row["URLs"],
            }
            for _, row in group.iterrows()
        )

    return MergedTopics(merged=merged_df, history=pd.DataFrame(merge_history), new_topics=new_topics)
# fmt: on
