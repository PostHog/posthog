---
npm/hog: patch
---

`hog setup` points every product at its `instrument-<product>` skill, such as `instrument-session-replay` and `instrument-mcp-analytics`. A product whose skill isn't published under that name yet gets a `hog skills search` command.
