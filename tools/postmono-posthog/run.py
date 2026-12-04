# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Build PostMono's model: `uv run --no-project tools/postmono-posthog/run.py model --root . --out model.json`.

The adapter uses the standard library only, so it runs before any environment sync.
"""

from postmono_posthog.cli import main

main()
