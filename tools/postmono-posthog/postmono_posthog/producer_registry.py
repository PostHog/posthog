"""R6: the evidence and facts producers, read from the marked steps of the plan job.

A producer's own change would be judged by the evidence it writes, so every producer script and every file it
declares it reads runs everything. The list comes from the workflow that runs them, so a new producer step cannot be
left out of the policy.

A step is marked by a comment line inside it: `# postmono: producer <evidence name> <output flag>`, or
`# postmono: facts <output flag>` for the step that resolves the stage. Its `run:` names one entry script under
`.github/scripts/` or `tools/`, and passes the output flag a path that ends in the evidence file's name. Each entry
script lists what else it reads in a literal `PRODUCER_INPUTS`: a module-level assignment in Python, and in JS the
line after a `// postmono: producer-inputs` marker. A script that its owner keeps free of PostMono's model has its
inputs in postmono.toml `[producers.inputs]` instead. Each script takes them from exactly one of the two, so a new
producer cannot be left out and no row outlives its script.
"""

import re
import ast
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from postmono_posthog.workflow import DiscoveryError, WorkflowText, indent_of

MARKER = re.compile(r"^\s*# postmono: (producer ([a-z_]+)|facts) (--[a-z-]+)\s*$")
SCRIPT = re.compile(r"(?:^|\s)((?:\.github/scripts|tools)/[A-Za-z0-9_./-]+\.(?:py|js))(?:\s|$)")
STEP = re.compile(r"^\s*- (name|uses|id|run):")
JS_INPUTS_MARKER = "// postmono: producer-inputs"
JS_INPUTS = re.compile(r"^const PRODUCER_INPUTS = \[((?:\s*'[^']+',?)*)\s*\]$")
INPUTS_NAME = "PRODUCER_INPUTS"
FACTS = "facts"


@dataclass(frozen=True, kw_only=True, slots=True)
class MarkedStep:
    # The evidence name, or `facts`.
    name: str
    flag: str
    text: str


@dataclass(frozen=True)
class Producer:
    # The evidence name, or `facts`.
    name: str
    script: str
    inputs: tuple[str, ...]


class ProducerRegistry:
    def __init__(self, root: Path, workflow: WorkflowText, job: str) -> None:
        self.root = root
        self.workflow = workflow
        self.job = job

    def read(self, evidence_files: dict[str, str], listed_inputs: dict[str, list[str]]) -> list[Producer]:
        producers: dict[str, Producer] = {}
        for step in self._marked_steps():
            name, flag, run = step.name, step.flag, step.text
            if name in producers:
                raise DiscoveryError(f"the {self.job} job marks two producers of {name}")
            if name != FACTS and name not in evidence_files:
                raise DiscoveryError(f"the {self.job} job marks a producer of {name}, which no [evidence] names")
            commands = "\n".join(line for line in run.split("\n") if not line.strip().startswith("#"))
            scripts = sorted(set(SCRIPT.findall(commands)))
            if len(scripts) != 1:
                raise DiscoveryError(f"the {name} producer step must run one script, not {scripts or 'none'}")
            if name != FACTS:
                self._check_output(name, flag, run, evidence_files[name])
            producers[name] = Producer(
                name=name, script=scripts[0], inputs=self._inputs(scripts[0], listed_inputs.get(scripts[0]))
            )
        missing = sorted({*evidence_files, FACTS} - set(producers))
        if missing:
            raise DiscoveryError(f"the {self.job} job marks no producer step for {', '.join(missing)}")
        marked = {producer.script for producer in producers.values()}
        stale = sorted(set(listed_inputs) - marked)
        if stale:
            raise DiscoveryError(f"[producers.inputs] names {', '.join(stale)}, which no marked producer step runs")
        return [producers[name] for name in sorted(producers)]

    def _marked_steps(self) -> list[MarkedStep]:
        lines = self.workflow.job(self.job)
        found: list[MarkedStep] = []
        for index, line in enumerate(lines):
            match = MARKER.match(line)
            if match is None:
                continue
            start = index
            while start > 0 and not STEP.match(lines[start]):
                start -= 1
            step_indent = indent_of(lines[start])
            end = index + 1
            while end < len(lines) and not (STEP.match(lines[end]) and indent_of(lines[end]) == step_indent):
                end += 1
            name = match.group(2) or FACTS
            found.append(MarkedStep(name=name, flag=match.group(3), text="\n".join(lines[start:end])))
        return found

    def _check_output(self, name: str, flag: str, run: str, file: str) -> None:
        try:
            tokens = shlex.split(" ".join(line.strip().rstrip("\\") for line in run.split("\n") if "#" not in line))
        except ValueError as error:
            raise DiscoveryError(f"the {name} producer step does not split as shell words: {error}") from error
        outputs = [tokens[i + 1] for i, token in enumerate(tokens[:-1]) if token == flag]
        if not any(PurePosixPath(output).name == file for output in outputs):
            raise DiscoveryError(f"the {name} producer step passes {flag} no path ending in {file}")

    def _inputs(self, script: str, listed: list[str] | None) -> tuple[str, ...]:
        path = self.root / script
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise DiscoveryError(f"cannot read the producer {script}: {error}") from error
        declared = self._python_inputs(script, text) if script.endswith(".py") else self._js_inputs(script, text)
        if declared is not None and listed is not None:
            raise DiscoveryError(f"{script} declares {INPUTS_NAME} and is also listed in [producers.inputs]")
        inputs = declared if declared is not None else listed
        if inputs is None:
            raise DiscoveryError(f"{script} declares no {INPUTS_NAME} and is not listed in [producers.inputs]")
        tracked = set(self._tracked(inputs))
        for declared in inputs:
            if declared not in tracked:
                raise DiscoveryError(f"{script} declares the input {declared}, which is no tracked file")
        return tuple(inputs)

    def _python_inputs(self, script: str, text: str) -> list[str] | None:
        try:
            tree = ast.parse(text)
        except SyntaxError as error:
            raise DiscoveryError(f"cannot parse {script}: {error}") from error
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else []
            if any(isinstance(target, ast.Name) and target.id == INPUTS_NAME for target in targets):
                try:
                    value = ast.literal_eval(node.value)
                except ValueError as error:
                    raise DiscoveryError(f"{script} {INPUTS_NAME} is not a literal") from error
                if isinstance(value, list) and all(isinstance(item, str) and item for item in value):
                    return value
                raise DiscoveryError(f"{script} {INPUTS_NAME} is not a list of paths")
        return None

    def _js_inputs(self, script: str, text: str) -> list[str] | None:
        lines = text.split("\n")
        if lines.count(JS_INPUTS_MARKER) == 0:
            return None
        if lines.count(JS_INPUTS_MARKER) != 1:
            raise DiscoveryError(f"{script} has more than one `{JS_INPUTS_MARKER}` line")
        following = lines[lines.index(JS_INPUTS_MARKER) + 1]
        match = JS_INPUTS.match(following)
        if match is None:
            raise DiscoveryError(f"{script} does not follow `{JS_INPUTS_MARKER}` with a literal PRODUCER_INPUTS")
        return re.findall(r"'([^']+)'", match.group(1))

    def _tracked(self, paths: list[str]) -> list[str]:
        if not paths:
            return []
        command = ["git", "ls-files", "-z", "--", *paths]
        try:
            # Read as bytes: text mode would turn a carriage return in a path into a line feed.
            output = subprocess.run(command, cwd=self.root, capture_output=True, check=True).stdout.decode("utf-8")
        except (OSError, subprocess.CalledProcessError) as error:
            raise DiscoveryError(f"cannot list the producer inputs: {error}") from error
        return [path for path in output.split("\0") if path]
