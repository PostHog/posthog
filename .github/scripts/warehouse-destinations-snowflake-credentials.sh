# GitHub grants OIDC permission to the full job. Keep the request credentials out of test subprocesses.
unset ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL

snowflake_state="$RUNNER_TEMP/warehouse-destinations-snowflake"
SNOWFLAKE_USERNAME="$(cat "$snowflake_state/username")"
SNOWFLAKE_PRIVATE_KEY="$(cat "$snowflake_state/private_key.pem")"
: "${SNOWFLAKE_USERNAME:?Snowflake run user is required}"
: "${SNOWFLAKE_PRIVATE_KEY:?Snowflake run key is required}"
export SNOWFLAKE_USERNAME SNOWFLAKE_PRIVATE_KEY
unset snowflake_state
