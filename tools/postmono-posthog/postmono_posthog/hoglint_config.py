"""R7: the files that make up Hoglint's policy and its runner.

The graph evidence comes from Hoglint, so a change to the policy it judges by would judge itself. Every file that
policy reads runs everything.
"""

import tomllib
from pathlib import Path

from postmono_posthog.workflow import DiscoveryError

CONFIG = "hoglint.toml"
RUNNER = ".github/scripts/hoglint_run.py"


class HoglintConfigReader:
    def __init__(self, root: Path) -> None:
        self.root = root

    def files(self) -> list[str]:
        """hoglint.toml, every local `extends` file it reaches, and the runner script. An `extends` entry with a `:`
        names a pack inside the pinned Hoglint, which the runner's pin covers."""
        seen: list[str] = []
        pending = [CONFIG]
        while pending:
            path = pending.pop(0)
            if path in seen:
                continue
            seen.append(path)
            pending.extend(entry for entry in self._extends(path) if ":" not in entry)
        if not (self.root / RUNNER).is_file():
            raise DiscoveryError(f"Hoglint's runner {RUNNER} is missing")
        return [*seen, RUNNER]

    def _extends(self, path: str) -> list[str]:
        try:
            data = tomllib.loads((self.root / path).read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise DiscoveryError(f"Hoglint config {path} is missing") from error
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise DiscoveryError(f"cannot parse Hoglint config {path}: {error}") from error
        extends = data.get("extends", [])
        if not isinstance(extends, list) or not all(isinstance(entry, str) for entry in extends):
            raise DiscoveryError(f"{path} extends is not a list of strings")
        return extends
