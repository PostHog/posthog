import os
import sys
import json
import subprocess
from pathlib import Path

import pytest

from postmono_posthog.cli import EXIT_NO_MODEL, Cli
from postmono_posthog.django_argv import DjangoArgvReader, RunElsewhere, RunElsewhereCheck
from postmono_posthog.django_matrix import DjangoMatrixCheck
from postmono_posthog.hoglint_config import HoglintConfigReader
from postmono_posthog.model import GroupComposer, ModelBuilder, glob_overlap
from postmono_posthog.paths_filter import FilterGroup, PathsFilterReader
from postmono_posthog.producer_registry import Producer, ProducerRegistry
from postmono_posthog.pytest_config import PytestConfigReader
from postmono_posthog.unit_tests import UnitTestFileCheck
from postmono_posthog.unit_tree import UnitTreeReader
from postmono_posthog.workflow import DiscoveryError, WorkflowText

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "tools" / "postmono"))

from postmono.config import ConfigReader  # noqa: E402


@pytest.fixture(scope="module")
def built_model(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("model") / "model.json"
    assert Cli().run(["model", "--root", str(REPO_ROOT), "--out", str(out)]) == 0
    return out


@pytest.mark.parametrize(
    "file, admitted",
    [
        ("posthog/models/team.py", True),
        ("posthog/README.md", False),
        ("posthog/templates/llms_txt.md", True),
        ("products/desktop/package.json", False),
        ("products/warehouse_sources/sources/stripe/source.py", False),
        ("products/desktop/prompts/x.md", False),
        ("products/signals/backend/prompts/judge.md", True),
        ("tools/postmono-posthog/postmono_posthog/model.py", True),
        ("pytest_boot_gc.py", True),
    ],
)
def test_model_admits_what_the_backend_and_runtime_filters_start(built_model: Path, file: str, admitted: bool) -> None:
    config = ConfigReader(built_model).read_model()
    assert config.admits(file) is admitted


@pytest.mark.parametrize(
    "file, shared, run_all",
    [
        ("posthog/api/team.py", True, False),
        ("common/hogvm/python/execute.py", True, True),
        ("pyproject.toml", False, True),
        ("products/conftest.py", False, True),
        ("products/Makefile", False, True),
        ("products/README.md", False, False),
        ("hoglint.toml", False, True),
        ("frontend/src/queries/schema.json", False, False),
        ("posthog/test/repo_invariants/test_x.py", False, False),
        ("pytest_boot_gc.py", False, True),
        (".github/scripts/turbo-discover.js", False, True),
    ],
)
def test_model_classes_shared_and_run_all_files(built_model: Path, file: str, shared: bool, run_all: bool) -> None:
    config = ConfigReader(built_model).read_model()
    assert (config.shared.match(file), config.run_all.match(file)) == (shared, run_all)


def test_model_carries_no_adapter_only_key(built_model: Path) -> None:
    model = json.loads(built_model.read_text())
    assert "model" not in model and "producers" not in model
    assert "extra_tests" not in model["units"] and "exclude" not in model["shared"]
    assert "reach_too" not in model["shared"]


def workflow(tmp_path: Path, filters: str) -> WorkflowText:
    path = tmp_path / "ci.yml"
    indented = "\n".join(f"                      {line}" if line else "" for line in filters.strip("\n").split("\n"))
    path.write_text(
        "jobs:\n"
        "    changes:\n"
        "        steps:\n"
        "            - uses: ./.depot/actions/paths-filter\n"
        "              id: filter\n"
        "              with:\n"
        "                  filters: |\n"
        f"{indented}\n"
        "    next:\n"
        "        steps: []\n"
    )
    return WorkflowText(path)


def test_paths_filter_reads_quoted_bare_and_brace_globs(tmp_path: Path) -> None:
    filters = """
backend:
  # a comment
  - 'posthog/**/*'
  - pytest.ini # loads for every run
  - 'bin/{a,b}.py'
  - '!**/*.md'
other:
  - added|modified: 'x/*.py'
"""
    group = PathsFilterReader(workflow(tmp_path, filters), "changes", "filter").groups(["backend"])["backend"]
    assert group == FilterGroup("backend", ("posthog/**/*", "pytest.ini", "bin/a.py", "bin/b.py"), ("**/*.md",))


@pytest.mark.parametrize(
    "item",
    ["- added|modified: 'x/*.py'", "- '!(x)/**'", "- '*(a|b)/x'", "- &anchor 'x'", "- 'a/{b,c'", "x/**"],
    ids=["status-prefix", "extglob-negation", "extglob-star", "anchor", "unbalanced-brace", "no-list-item"],
)
def test_paths_filter_refuses_a_line_it_would_read_differently(tmp_path: Path, item: str) -> None:
    filters = f"backend:\n  - 'posthog/**'\n  {item}\n"
    with pytest.raises(DiscoveryError):
        PathsFilterReader(workflow(tmp_path, filters), "changes", "filter").groups(["backend"])


def test_paths_filter_refuses_a_missing_group(tmp_path: Path) -> None:
    with pytest.raises(DiscoveryError, match="no group schema"):
        PathsFilterReader(workflow(tmp_path, "backend:\n  - 'x'\n"), "changes", "filter").groups(["backend", "schema"])


def test_composer_refuses_an_exclude_that_would_cancel_another_group() -> None:
    skills = FilterGroup("skills", ("products/*/skills/**",), ())
    prompts = FilterGroup("prompts", ("products/**/prompts/**/*.md",), ("products/desktop/**",))
    assert GroupComposer(glob_overlap).compose([skills, prompts])[:3] == [
        "products/**/prompts/**/*.md",
        "!products/desktop/**",
        "products/*/skills/**",
    ]
    broad = FilterGroup("broad", ("x/**",), ("**/*.md",))
    with pytest.raises(DiscoveryError):
        GroupComposer(glob_overlap).compose([broad, prompts])


def git_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, env=env)
    return tmp_path


def test_pytest_reader_resolves_plugins_on_pythonpath(tmp_path: Path) -> None:
    ini = "[pytest]\npythonpath = . common\naddopts = -p no:warnings -p boot_gc --reuse-db\n"
    root = git_repo(tmp_path, {"pytest.ini": ini, "common/boot_gc.py": ""})
    config = PytestConfigReader(root).read()
    assert config.plugin_files == ("common/boot_gc.py",)
    assert config.test_globs() == ["**/test_*.py", "**/*_test.py"]


@pytest.mark.parametrize(
    "files",
    [
        {"pytest.ini": "[pytest]\naddopts = -p missing_plugin\n"},
        {"pytest.ini": "[pytest]\naddopts = --snapshot-default-extension=x\n"},
        {
            "pytest.ini": "[pytest]\n",
            "evals/pytest.ini": "[pytest]\npython_files = eval_*.py\n",
            "evals/test_judge.py": "",
        },
    ],
    ids=["plugin-not-found", "snapshot-option", "nested-python-files-over-root-tests"],
)
def test_pytest_reader_refuses_a_config_whose_tests_it_cannot_name(tmp_path: Path, files: dict[str, str]) -> None:
    with pytest.raises(DiscoveryError):
        PytestConfigReader(git_repo(tmp_path, files)).read()


def test_hoglint_reader_refuses_a_missing_local_extends(tmp_path: Path) -> None:
    root = git_repo(
        tmp_path,
        {"hoglint.toml": 'extends = ["hoglint:django", "presets/gone.toml"]\n', ".github/scripts/hoglint_run.py": ""},
    )
    with pytest.raises(DiscoveryError, match="presets/gone.toml"):
        HoglintConfigReader(root).files()


def test_unit_tree_resolves_a_symlink_in_the_unit_parent(tmp_path: Path) -> None:
    root = git_repo(tmp_path, {"products/alpha/a.py": "", "shared/config.toml": ""})
    (root / "products" / "ruff.toml").symlink_to("../shared/config.toml")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    assert UnitTreeReader(root).read("products/*").link_targets == ("shared/config.toml", "shared/config.toml/**")


def test_unit_tree_refuses_a_symlink_out_of_the_repo(tmp_path: Path) -> None:
    root = git_repo(tmp_path, {"products/alpha/a.py": ""})
    (root / "products" / "outside").symlink_to("../../elsewhere")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    with pytest.raises(DiscoveryError):
        UnitTreeReader(root).read("products/*")


def matrix_workflow(tmp_path: Path, row: str) -> WorkflowText:
    path = tmp_path / "ci.yml"
    path.write_text(f"jobs:\n    build_django_matrix:\n        run: |\n          [{{\n{row}\n          }}]\n")
    return WorkflowText(path)


@pytest.mark.parametrize(
    "row, variants",
    [
        ('            segment: "Core",\n            compat: true,', ["core"]),
        ('            segment: "Core",\n            "debug-leg": false,', ["core"]),
        ('            segment: "Core",', ["core", "poe"]),
    ],
    ids=["row-without-variant", "unknown-flag", "variant-without-row"],
)
def test_django_matrix_check_refuses_rows_and_variants_that_disagree(
    tmp_path: Path, row: str, variants: list[str]
) -> None:
    with pytest.raises(DiscoveryError):
        DjangoMatrixCheck(matrix_workflow(tmp_path, row), "build_django_matrix").check(variants)


def test_model_writes_no_file_when_a_reader_refuses(tmp_path: Path) -> None:
    out = tmp_path / "model.json"
    assert Cli().run(["model", "--root", str(tmp_path), "--out", str(out)]) == EXIT_NO_MODEL
    assert not out.exists()


@pytest.mark.parametrize(
    "old, new, refusal",
    [
        ("[model]\n", '[model]\npath = "tools/x.py"\n', "[model] has unknown keys path"),
        ('extra_tests = ["', 'extra_tests = ["../outside/*.ambr", "', "'../outside/*.ambr', which is no relative path"),
        ('extra_tests = ["', 'extra_tests = ["!', "which is no relative path"),
    ],
)
def test_model_refuses_a_decision_the_core_would_not_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old: str, new: str, refusal: str
) -> None:
    policy = (REPO_ROOT / "postmono.toml").read_text()
    assert old in policy
    (tmp_path / "postmono.toml").write_text(policy.replace(old, new, 1))
    out = tmp_path / "model.json"
    assert Cli().run(["model", "--root", str(tmp_path), "--out", str(out)]) == EXIT_NO_MODEL
    assert refusal in capsys.readouterr().err
    assert not out.exists()


def test_model_builds_empty_ok_and_testless_from_the_tree(built_model: Path) -> None:
    model = json.loads(built_model.read_text())
    assert model["suites"]["django"]["empty_ok"] == ["posthog/dags/**/*.py"]
    assert "run_elsewhere" not in model["suites"]["django"]
    assert {"links", "persons", "mobile"} <= set(model["units"]["testless"])
    assert "batch_exports" not in model["units"]["testless"]


DJANGO_JOB = """jobs:
    django:
        steps:
            - run: |
                  # postmono: django.core
                  CORE_TARGETS=(posthog ee/)
                  # postmono: django.temporal
                  TEMPORAL_TARGETS=(posthog/temporal)
                  # postmono: django.ignores
                  DJANGO_IGNORES=(--ignore=posthog/temporal --ignore=posthog/dags)
    dagster:
        steps:
            - run: |
                  TEST_TARGETS=(posthog/dags products/*/dags)
"""


@pytest.mark.parametrize(
    "old, new",
    [
        ("                  # postmono: django.temporal\n", ""),
        ("# postmono: django.temporal", "# postmono: django.core"),
        ("CORE_TARGETS=(posthog ee/)", "CORE_TARGETS=($TARGETS)"),
        ("--ignore=posthog/dags)", "--ignore=posthog/dags --ignore=posthog/api)"),
        ("TEST_TARGETS=(posthog/dags products/*/dags)", "TEST_TARGETS=(products/*/dags)"),
    ],
    ids=["marker-missing", "marker-twice", "not-literal", "ignored-subtree-not-named", "named-workflow-never-runs-it"],
)
def test_django_argv_refuses_what_it_cannot_tie_to_a_runner(tmp_path: Path, old: str, new: str) -> None:
    assert old in DJANGO_JOB
    (tmp_path / "ci.yml").write_text(DJANGO_JOB.replace(old, new, 1))
    elsewhere = [RunElsewhere(path="posthog/dags", workflow="ci.yml", job="dagster", empty_ok=True)]
    with pytest.raises(DiscoveryError):
        argv = DjangoArgvReader(WorkflowText(tmp_path / "ci.yml"), "django").read(["core", "temporal"])
        RunElsewhereCheck(tmp_path).check(argv, elsewhere)


def test_unit_test_check_names_units_whose_only_tests_run_elsewhere(tmp_path: Path) -> None:
    conftest = '_SUBTREES_RUN_ELSEWHERE = ("gamma/vendors",)\n'
    files = {
        "products/conftest.py": conftest,
        "products/alpha/backend/test/test_api.py": "",
        "products/beta/dags/tests/test_job.py": "",
        "products/beta/backend/api.py": "",
        "products/gamma/vendors/test_stripe.py": "",
    }
    root = git_repo(tmp_path, files)
    assert UnitTestFileCheck(root, ("test_*.py",)).testless("products") == ["beta", "gamma"]


def test_unit_test_check_refuses_a_test_directory_without_a_test_module(tmp_path: Path) -> None:
    files = {
        "products/conftest.py": "_SUBTREES_RUN_ELSEWHERE = ()\n",
        "products/alpha/backend/tests/check_api.py": "",
    }
    with pytest.raises(DiscoveryError, match="products/alpha"):
        UnitTestFileCheck(git_repo(tmp_path, files), ("test_*.py",)).testless("products")


PLAN_JOB = """jobs:
    plan:
        steps:
            - name: Resolve the stage
              # postmono: facts --facts
              run: node .github/scripts/facts.js --facts "$PM/facts.json"
            - name: Read the graph
              # postmono: producer graph --out
              run: uv run --no-project .github/scripts/graph.py --out "$PM/tmp/graph.json" && mv a b
"""
PRODUCERS = {
    ".github/scripts/facts.js": "// postmono: producer-inputs\nconst PRODUCER_INPUTS = ['.github/scripts/skips.js']\n",
    ".github/scripts/skips.js": "",
    ".github/scripts/graph.py": "PRODUCER_INPUTS = []\n",
}


def test_producer_registry_reads_the_marked_steps(tmp_path: Path) -> None:
    root = git_repo(tmp_path, {**PRODUCERS, "ci.yml": PLAN_JOB})
    producers = ProducerRegistry(root, WorkflowText(root / "ci.yml"), "plan").read({"graph": "graph.json"}, {})
    assert [(p.name, p.script, p.inputs) for p in producers] == [
        ("facts", ".github/scripts/facts.js", (".github/scripts/skips.js",)),
        ("graph", ".github/scripts/graph.py", ()),
    ]


@pytest.mark.parametrize(
    "old, new, evidence",
    [
        ("", "", {"graph": "graph.json", "links": "links.json"}),
        ("# postmono: producer graph --out", "# postmono: producer graph --path", {"graph": "graph.json"}),
        ('"$PM/tmp/graph.json"', '"$PM/tmp/other.json"', {"graph": "graph.json"}),
        ("uv run", "node .github/scripts/facts.js && uv run", {"graph": "graph.json"}),
        ("graph.py --out", "missing.py --out", {"graph": "graph.json"}),
    ],
    ids=["evidence-without-producer", "wrong-output-flag", "wrong-output-file", "two-scripts", "script-missing"],
)
def test_producer_registry_refuses_a_step_it_cannot_tie_to_its_evidence(
    tmp_path: Path, old: str, new: str, evidence: dict[str, str]
) -> None:
    root = git_repo(tmp_path, {**PRODUCERS, "ci.yml": PLAN_JOB.replace(old, new, 1) if old else PLAN_JOB})
    with pytest.raises(DiscoveryError):
        ProducerRegistry(root, WorkflowText(root / "ci.yml"), "plan").read(evidence, {})


@pytest.mark.parametrize(
    "script",
    ["import os\n", "PRODUCER_INPUTS = ['.github/scripts/gone.py']\n"],
    ids=["no-inputs-list", "input-not-tracked"],
)
def test_producer_registry_refuses_an_undeclared_or_missing_input(tmp_path: Path, script: str) -> None:
    root = git_repo(tmp_path, {**PRODUCERS, ".github/scripts/graph.py": script, "ci.yml": PLAN_JOB})
    with pytest.raises(DiscoveryError):
        ProducerRegistry(root, WorkflowText(root / "ci.yml"), "plan").read({"graph": "graph.json"}, {})


def read_graph_producers(root: Path, listed: dict[str, list[str]]) -> list[Producer]:
    return ProducerRegistry(root, WorkflowText(root / "ci.yml"), "plan").read({"graph": "graph.json"}, listed)


def test_producer_registry_takes_the_inputs_of_a_script_without_a_declaration_from_the_table(tmp_path: Path) -> None:
    root = git_repo(tmp_path, {**PRODUCERS, ".github/scripts/graph.py": "import os\n", "ci.yml": PLAN_JOB})
    producers = read_graph_producers(root, {".github/scripts/graph.py": [".github/scripts/skips.js"]})
    assert [p.inputs for p in producers if p.name == "graph"] == [(".github/scripts/skips.js",)]


@pytest.mark.parametrize(
    "script, listed",
    [
        ("PRODUCER_INPUTS = []\n", {".github/scripts/graph.py": [".github/scripts/skips.js"]}),
        ("import os\n", {}),
        ("PRODUCER_INPUTS = []\n", {".github/scripts/unknown.py": []}),
        ("import os\n", {".github/scripts/graph.py": [".github/scripts/gone.py"]}),
    ],
    ids=["both-sources", "neither-source", "row-for-unknown-script", "listed-input-not-tracked"],
)
def test_producer_registry_refuses_inputs_not_from_exactly_one_source(
    tmp_path: Path, script: str, listed: dict[str, list[str]]
) -> None:
    root = git_repo(tmp_path, {**PRODUCERS, ".github/scripts/graph.py": script, "ci.yml": PLAN_JOB})
    with pytest.raises(DiscoveryError):
        read_graph_producers(root, listed)


@pytest.mark.parametrize(
    "inputs",
    ['"x.py" = "yy"', '"x.py" = [""]', '"x.py" = ["../y.py"]', '"../x.py" = []', '"x.py" = ["!y.py"]'],
    ids=["not-a-list", "empty-entry", "path-escapes-repo", "script-escapes-repo", "negated-glob"],
)
def test_model_refuses_a_malformed_producer_inputs_table(tmp_path: Path, inputs: str) -> None:
    lists = "[units]\nextra_tests = []\n[shared]\nexclude = []\nreach_too = []\n"
    policy = '[model]\nbuilder = "x"\n' + lists + "[producers.inputs]\n" + inputs + "\n"
    (tmp_path / "postmono.toml").write_text(policy)
    with pytest.raises(DiscoveryError, match="producers.inputs"):
        ModelBuilder(tmp_path).build()


@pytest.mark.parametrize(
    "files, globs",
    [([".github/scripts/graph.py"], ()), (["posthog/api.py"], ("tools/postmono/**",)), (["posthog/README.md"], ())],
    ids=["producer-not-started", "self-path-not-listed", "excluded"],
)
def test_model_refuses_a_producer_the_backend_filter_never_starts(files: list[str], globs: tuple[str, ...]) -> None:
    backend = FilterGroup("backend", ("posthog/**",), ("**/*.md",))
    with pytest.raises(DiscoveryError, match="backend filter"):
        ModelBuilder(REPO_ROOT)._check_started(backend, files, globs)
