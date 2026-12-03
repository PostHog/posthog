Assistant: A weekly count is a governed shape, so I search the catalog with its key terms first.
[Runs posthog:exec({ "command": "call metric-list {\"search\": \"weekly active users, wau\"}" })]
Assistant: No name, acronym, or all-words match, so I page through the whole catalog.
[Runs posthog:exec({ "command": "call metric-list {\"limit\": 100}" })]
Assistant: No metric covers weekly active users, approved or proposed, so I fall through to the query tools and confirm the schema.
