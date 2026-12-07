# Pinned to the Redis writer: jobs are polled right after they are created, and a replica can lag.
# Prompt and keyword suggestion jobs, setup jobs and shadow traces share it under their own key prefixes.
SUGGESTION_CACHE_ALIAS = "aeo_prompt_suggestions"
