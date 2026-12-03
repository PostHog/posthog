import sys
import json
import argparse
from pathlib import Path
from typing import Any

from postmono.config import ConfigChecker, ConfigError, ConfigReader
from postmono.inputs import ChangeReader, EvidenceReader, FactsReader, InputError, Inventory, RevisionReader, Revisions
from postmono.planner import Planner

# A failure writes no plan, so the caller falls back to its full run.
EXIT_NO_PLAN = 2


class PlanExplainer:
    """Renders a written plan, one line per target. It never recomputes anything."""

    def __init__(self, plan: dict[str, Any]) -> None:
        self.plan = plan

    def lines(self) -> list[str]:
        lines = [f"stage {self.plan['stage']} (full_pass={str(self.plan['full_pass']).lower()})"]
        if not self.plan["admission"]["started"]:
            lines.append("no admitted file: nothing starts")
        for file in self.plan["admission"]["uncertain"]:
            lines.append(f"admitted but claimed by no rule: {file}")
        for target, entry in self.plan["targets"].items():
            if entry["verdict"] == "unaffected":
                continue
            lines.append(self._headline(target, entry))
            for obligation in entry.get("obligations", []):
                lines.append(f"    {obligation['kind']}: {', '.join(obligation['witness'])}")
            for decision in entry.get("decisions", []):
                why = self.plan["decisions"].get(decision, {}).get("why", "")
                lines.append(f"    {decision}: {why}" if why else f"    {decision}")
        return lines

    def _headline(self, target: str, entry: dict[str, Any]) -> str:
        verdict = entry["verdict"]
        if verdict == "deferred":
            return f"{target}: deferred to {', '.join(entry['later'])}"
        if verdict == "skipped":
            return f"{target}: skipped ({entry['reason']})"
        if "variants" not in entry:
            return f"{target}: run"
        parts = []
        for variant, decision in entry["variants"].items():
            if decision["run"] == "subset":
                parts.append(f"{variant} {len(decision['files'])} files")
            else:
                parts.append(f"{variant} {decision['run']}")
        return f"{target}: run ({'; '.join(parts)})"


class Cli:
    def __init__(self) -> None:
        self.parser = self._parser()

    def _parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(prog="postmono", description="Plans which test suites a change needs.")
        commands = parser.add_subparsers(dest="command", required=True)
        pick = commands.add_parser("pick", help="write the test plan for a change")
        pick.add_argument("--root", type=Path, default=Path("."), help="repository root (default: .)")
        pick.add_argument("--config", type=Path, help="policy file (default: <root>/postmono.toml)")
        pick.add_argument(
            "--evidence-dir",
            type=Path,
            help="where the evidence files sit, outside --root; without it every evidence file reads as missing",
        )
        pick.add_argument(
            "--require-stamps",
            action="store_true",
            help="read an evidence file without a head stamp as missing; needs --base and --head",
        )
        changes = pick.add_mutually_exclusive_group(required=True)
        changes.add_argument("--base", help="base revision; needs --head")
        changes.add_argument("--diff-file", type=Path, help="`git diff --name-status --no-renames` output")
        pick.add_argument("--head", help="head revision")
        stage = pick.add_mutually_exclusive_group(required=True)
        stage.add_argument("--facts", type=Path, help="facts.json from the job that resolves the stage")
        stage.add_argument("--stage", help="plan for this stage with full_pass false, for local runs")
        pick.add_argument("--out", type=Path, required=True, help="where to write plan.json")
        pick.add_argument("--explain", action="store_true", help="print the written plan")
        check = commands.add_parser("check", help="check the policy file")
        check.add_argument("--root", type=Path, help="repository root; also checks every [[inputs]] unit exists")
        check.add_argument("--config", type=Path, help="policy file (default: <root>/postmono.toml)")
        return parser

    def _check(self, args: argparse.Namespace) -> int:
        config_path = args.config or (args.root or Path(".")) / "postmono.toml"
        config = ConfigReader(config_path).read()
        if args.root is not None:
            ConfigChecker(config).check_units(Inventory.scan(args.root, config).ids)
        sys.stdout.write(f"{config_path}: ok\n")
        return 0

    def run(self, argv: list[str]) -> int:
        args = self.parser.parse_args(argv)
        try:
            if args.command == "check":
                return self._check(args)
            return self._pick(args)
        except (ConfigError, InputError) as error:
            sys.stderr.write(f"postmono: {error}\n")
            return EXIT_NO_PLAN

    def _pick(self, args: argparse.Namespace) -> int:
        root: Path = args.root
        if args.require_stamps and args.base is None:
            raise InputError("--require-stamps needs --base and --head, since a diff file names no revision")
        config = ConfigReader(args.config or root / "postmono.toml").read()
        revisions = Revisions(base=None, head=None)
        if args.base is not None:
            if args.head is None:
                raise InputError("--base needs --head")
            # Resolved first, so git diff only ever gets full SHAs and never a value it would read as an option.
            revision_reader = RevisionReader()
            base, head = revision_reader.sha(root, args.base), revision_reader.sha(root, args.head)
            # Units come from the directories under --root, so a checkout of another commit would plan another tree.
            if args.require_stamps and revision_reader.sha(root, "HEAD") != head:
                raise InputError(f"--root has not checked out --head {head}, so its units are another tree's")
            changes = ChangeReader().from_git(root, base, head)
            revisions = Revisions(base=base, head=head)
        else:
            changes = ChangeReader().from_file(args.diff_file)
        facts = FactsReader().from_file(args.facts) if args.facts else FactsReader().for_stage(args.stage)
        reader = EvidenceReader(args.evidence_dir, root, revisions, args.require_stamps)
        evidence = reader.read(config, changes)
        plan = Planner(config, Inventory.scan(root, config), changes, evidence, facts).plan()
        args.out.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n")
        if args.explain:
            sys.stdout.write("\n".join(PlanExplainer(plan).lines()) + "\n")
        return 0


def main() -> None:
    sys.exit(Cli().run(sys.argv[1:]))
