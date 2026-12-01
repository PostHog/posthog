PROPERTY_MATH_FUNCTIONS = {
    "sum": "sum",
    "avg": "avg",
    "min": "min",
    "max": "max",
    "median": "quantile(0.50)",
    "p75": "quantile(0.75)",
    "p90": "quantile(0.90)",
    "p95": "quantile(0.95)",
    "p99": "quantile(0.99)",
}

COUNT_PER_ACTOR_MATH_FUNCTIONS = {
    "avg_count_per_actor": "avg",
    "min_count_per_actor": "min",
    "max_count_per_actor": "max",
    "median_count_per_actor": "quantile(0.50)",
    "p75_count_per_actor": "quantile(0.75)",
    "p90_count_per_actor": "quantile(0.90)",
    "p95_count_per_actor": "quantile(0.95)",
    "p99_count_per_actor": "quantile(0.99)",
}

# Custom percentiles take their level from `math_percentile`, so they have no fixed function above
CUSTOM_PERCENTILE_MATH_TYPES = ["custom_percentile", "custom_percentile_count_per_actor"]
# Trimmed means take their percentile range from `math_trim_lower_percentile` and `math_trim_upper_percentile`
TRIMMED_MEAN_MATH_TYPES = ["trimmed_mean", "trimmed_mean_count_per_actor"]

ALL_SUPPORTED_MATH_FUNCTIONS = [
    *list(PROPERTY_MATH_FUNCTIONS.keys()),
    *list(COUNT_PER_ACTOR_MATH_FUNCTIONS.keys()),
    *CUSTOM_PERCENTILE_MATH_TYPES,
    *TRIMMED_MEAN_MATH_TYPES,
]
