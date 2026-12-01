# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Run PostMono: `uv run --no-project tools/postmono/run.py pick ...` from the repo root.

The core uses the standard library only, so it needs uv and no project environment.
"""

from postmono.cli import main

main()
