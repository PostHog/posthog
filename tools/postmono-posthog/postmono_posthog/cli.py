import sys
import json
import argparse
from pathlib import Path

from postmono_posthog.model import ModelBuilder
from postmono_posthog.workflow import DiscoveryError

# The core's EXIT_NO_PLAN: no file is written, and CI runs its full fallback.
EXIT_NO_MODEL = 2


class Cli:
    def __init__(self) -> None:
        self.parser = argparse.ArgumentParser(
            prog="postmono-posthog", description="Builds PostMono's model from postmono.toml and the repo."
        )
        commands = self.parser.add_subparsers(dest="command", required=True)
        model = commands.add_parser("model", help="write the full model that `postmono pick --model` reads")
        model.add_argument("--root", type=Path, default=Path("."), help="repository root (default: .)")
        model.add_argument("--out", type=Path, required=True, help="where to write model.json")

    def run(self, argv: list[str]) -> int:
        args = self.parser.parse_args(argv)
        try:
            model = ModelBuilder(args.root).build()
        except DiscoveryError as error:
            sys.stderr.write(f"postmono-posthog: {error}\n")
            return EXIT_NO_MODEL
        args.out.write_text(json.dumps(model, indent=2, sort_keys=True) + "\n")
        return 0


def main() -> None:
    sys.exit(Cli().run(sys.argv[1:]))
