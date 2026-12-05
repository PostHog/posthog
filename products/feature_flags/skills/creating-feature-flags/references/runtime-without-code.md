# Picking where a flag evaluates without the code

Without the code, pick `all`. A flag set to `client` or `server` never reaches the other side, so a wrong narrow pick turns the feature off there with no error.

`experiment-setup-context` lists which of the project's SDKs send flag calls. Use it only to say whether the person could narrow the flag later.

- Use that tool only if it's in your tool list or `search experiment-setup-context` returns it. Don't `info` or `call` it to check.
- Don't mention the tool, or that it's missing, to the person.
- It counts multivariate flag calls only, so it can't show where an on/off flag gets checked.
