# Today

## Highlight sources ("For you today")

Today ranks facts that other products find and shows the best few.
The product that owns the data owns its source: the query, the thresholds, and the copy.
The foundation product `products/highlights/` owns the source contract and the shared helpers, so a producer never imports Today.
Today owns the registry, the runtime `Context`, the ranking, the storage, and the trend detection.
Today also owns the pulse: the routine and key-metric tiles, pinned numbers, and the home dashboard source.
These live in `backend/logic/today_highlights/` and Today declares them in `backend/facade/today_highlights.py`.

**A source that another team owns lives in that team's product, never in `products/today/`.**
The how-to for a product team is the `adding-today-highlights` skill (`.agents/skills/adding-today-highlights/SKILL.md`), because a producer works in its own product and never loads this file.

Today finds every declaration through `posthog.products.load_product_modules`, so a new source changes no backend file in Today.
The registry raises on a missing declaration, an unusable entry, or a source name that another product already uses.
It also records the product that declares each source, and the row icon comes from that product (`PRODUCT_ICONS` in `frontend/src/scenes/project-homepage/today/todayRowIcons.tsx`).

The highlights facade (`contracts.py`, `enums.py`, `api.py`) and Today's `facade/testing.py` are a contract with every producing product.
Change them only in a backward-compatible way: an added field gets a default, because Today validates stored results against these types.
`products/highlights/` imports no other product. Hoglint gives it the foundation role, so an import of a feature product fails CI.
A producer that imports Today outside its tests closes a package cycle with every product that Today reads.

**Status:** every other team's source lives in its own product.
`backend/logic/highlight_sources/` and its `SOURCE` lookup are gone, so a file there no longer loads.
