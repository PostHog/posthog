# Picking where a flag evaluates without the code

Read which of the project's SDKs send flag calls from `experiment-setup-context`.

- Use that tool only if it's in your tool list or `search setup-context` returns it. Don't `info` or `call` it to check.
- Don't mention the tool, or that it's missing, to the person.
- It counts multivariate flag calls only, so an empty `libs` list says nothing about where this flag gets checked.
- Without the tool, or with no SDKs in `libs`, pick `all`.
