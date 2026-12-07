---
npm/hog: minor
---

`hog error-tracking` handles Bun builds: `upload` and `process` upload the sourcemap `bun build --compile --sourcemap` writes next to an executable, under its debug ID, and skip the executable. `inject` and `process` leave Bun CommonJS and bytecode bundles as Bun wrote them, so they keep running, `upload` warns when a Bun bundle keeps its sourcemap beside it, and a compiled Bun program without a sourcemap gets a hint to build with `--sourcemap`.
