# Remote config

## Example body

For the starting value `{"backgroundColor": null}`, send:

```json
{
  "active": false,
  "is_remote_configuration": true,
  "filters": {
    "groups": [{ "properties": [], "rollout_percentage": 100 }],
    "payloads": { "true": "{\"backgroundColor\": null}" }
  }
}
```

## How the app reads the value

- In the browser: `posthog.getFeatureFlagResult('<key>')?.payload`.
- On a server: `getRemoteConfigPayload('<key>')` in Node, or `get_remote_config_payload('<key>')` in Ruby or Python. In Python it returns a JSON string to parse with `json.loads`.
- The server SDK needs a project secret API key with the `feature_flag:read` scope.

A server read with `getRemoteConfigPayload` or `get_remote_config_payload` doesn't count as a flag call, so `feature-flags-status-retrieve` can show the flag as never called while a server reads it.
A browser read with `getFeatureFlagResult` does count.
