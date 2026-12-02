"""Executable module entrypoint (`python -m products.knowledge_writer.facts_cli`)."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
