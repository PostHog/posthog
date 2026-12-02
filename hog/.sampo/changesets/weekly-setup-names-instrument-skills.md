---
npm/hog: patch
---

`hog setup` now names each product's setup skill as `instrument-<product>`, such as `instrument-session-replay`, `instrument-experiments`, `instrument-surveys` and `instrument-mcp-analytics`. A product whose skill isn't published under that name yet still gets a `hog skills search` command.
