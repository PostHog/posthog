# Sourced by .github/workflows/ci-warehouse-destinations.yml, in each step that talks to Snowflake.
#
# Decodes SNOWFLAKE_PRIVATE_KEY_B64 into SNOWFLAKE_PRIVATE_KEY, the PEM key the tests read.
# GitHub masks the secret itself but not text derived from it, so every line of the key is masked first.
# Empty variables are unset, so the test gate names them as missing instead of the connector failing later.

if [ -n "${SNOWFLAKE_PRIVATE_KEY_B64:-}" ]; then
    # Whitespace from a copy and paste is not part of the value.
    if ! SNOWFLAKE_PRIVATE_KEY="$(printf '%s' "$SNOWFLAKE_PRIVATE_KEY_B64" | tr -d '[:space:]' | base64 --decode 2>/dev/null)"; then
        echo "::error::WAREHOUSE_DESTINATIONS_SNOWFLAKE_PRIVATE_KEY_B64 is not valid base64. Encode the rsa_key.p8 file as one base64 line."
        return 1
    fi
    if [[ "$SNOWFLAKE_PRIVATE_KEY" != "-----BEGIN "* ]]; then
        echo "::error::WAREHOUSE_DESTINATIONS_SNOWFLAKE_PRIVATE_KEY_B64 does not decode to a PEM key. Encode the rsa_key.p8 file once, not its base64."
        return 1
    fi
    while IFS= read -r line; do
        if [ -n "$line" ]; then
            echo "::add-mask::$line"
        fi
    done <<< "$SNOWFLAKE_PRIVATE_KEY"
    export SNOWFLAKE_PRIVATE_KEY
fi
unset SNOWFLAKE_PRIVATE_KEY_B64

missing=()
for name in SNOWFLAKE_ACCOUNT SNOWFLAKE_USERNAME SNOWFLAKE_WAREHOUSE SNOWFLAKE_ROLE SNOWFLAKE_PRIVATE_KEY SNOWFLAKE_PRIVATE_KEY_PASSPHRASE; do
    if [ -z "${!name:-}" ]; then
        missing+=("$name")
        unset "$name"
    fi
done
if [ "${#missing[@]}" -gt 0 ]; then
    # The org secrets carry a WAREHOUSE_DESTINATIONS_ prefix, and the key is stored base64-encoded.
    secrets=$(printf 'WAREHOUSE_DESTINATIONS_%s ' "${missing[@]}" | sed 's/_PRIVATE_KEY /_PRIVATE_KEY_B64 /')
    echo "::error::These org secrets are not set or not shared with this repository: ${secrets% }"
fi
unset missing name line secrets
