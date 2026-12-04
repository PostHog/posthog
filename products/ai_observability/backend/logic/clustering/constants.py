from typing import Literal

ClusterTrendLevel = Literal["trace", "generation"]

# HDBSCAN requires at least five items per group and disallows a single cluster by default.
MIN_CLUSTERING_ITEMS = 10
TRACE_LOOKBACK_DAYS = 7
MAX_JOBS_PER_TEAM = 10
TOP_CLUSTER_COUNT = 4
# The clusters page lists runs over the same days, so every run Home shows is one the clusters page can open.
LATEST_RUN_LOOKBACK_DAYS = 90
TRACE_CLUSTERS_EVENT = "$ai_trace_clusters"
TRACE_TREND_DAY_EVENT = "$ai_trace_trend_day"
# HDBSCAN's label for the items it places in no cluster.
NOISE_CLUSTER_ID = -1
