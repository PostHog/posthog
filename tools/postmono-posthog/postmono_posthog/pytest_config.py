"""R2: what pytest collects as a test file and which plugin modules it loads for every run."""

import shlex
import tomllib
import subprocess
import configparser
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from postmono_posthog.workflow import DiscoveryError

# pytest's default when no config sets python_files.
DEFAULT_PYTHON_FILES = ("test_*.py", "*_test.py")
CONFIG_NAMES = ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")


@dataclass(frozen=True)
class PytestConfig:
    python_files: tuple[str, ...]
    # Repo paths of the modules `-p <module>` loads, which run before any test or conftest.
    plugin_files: tuple[str, ...]

    def test_globs(self) -> list[str]:
        return [f"**/{pattern}" for pattern in self.python_files]


class PytestConfigReader:
    """Reads the root pytest.ini and refuses a config whose test files it cannot name exactly.

    A nested config that sets its own python_files is accepted only when its directory holds no file the root patterns
    match, since pytest would read that tree with other patterns and the root globs would misname its tests.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def read(self) -> PytestConfig:
        section = self._root_section()
        python_files = tuple(section.get("python_files", "").split()) or DEFAULT_PYTHON_FILES
        addopts = section.get("addopts", "")
        if "--snapshot-" in addopts:
            raise DiscoveryError("pytest.ini addopts sets a --snapshot- option, so the snapshot glob may be wrong")
        pythonpath = section.get("pythonpath", "").split() or ["."]
        plugins = [self._module_file(module, pythonpath) for module in self._plugins(addopts)]
        self._check_nested(python_files)
        return PytestConfig(python_files=python_files, plugin_files=tuple(plugins))

    def _root_section(self) -> dict[str, str]:
        parser = configparser.ConfigParser(interpolation=None)
        try:
            read = parser.read(self.root / "pytest.ini", encoding="utf-8")
        except configparser.Error as error:
            raise DiscoveryError(f"cannot parse pytest.ini: {error}") from error
        if not read or not parser.has_section("pytest"):
            raise DiscoveryError("the root pytest.ini is missing or has no [pytest] section")
        return dict(parser["pytest"])

    def _plugins(self, addopts: str) -> list[str]:
        try:
            tokens = shlex.split(addopts)
        except ValueError as error:
            raise DiscoveryError(f"cannot split pytest.ini addopts: {error}") from error
        modules: list[str] = []
        for index, token in enumerate(tokens):
            if token == "-p":
                if index + 1 == len(tokens):
                    raise DiscoveryError("pytest.ini addopts ends with -p and no module")
                name = tokens[index + 1]
            elif token.startswith("-p") and not token.startswith("--"):
                name = token[2:]
            else:
                continue
            if not name.startswith("no:"):
                modules.append(name)
        return modules

    def _module_file(self, module: str, pythonpath: list[str]) -> str:
        relative = PurePosixPath(*module.split("."))
        for directory in pythonpath:
            for candidate in (relative.with_suffix(".py"), relative / "__init__.py"):
                path = PurePosixPath(directory) / candidate
                if (self.root / path).is_file():
                    return path.as_posix().removeprefix("./")
        raise DiscoveryError(f"pytest plugin {module!r} resolves to no file on pythonpath {' '.join(pythonpath)}")

    def _tracked(self) -> list[str]:
        command = ["git", "ls-files", "-z"]
        try:
            # Read as bytes: text mode would turn a carriage return in a path into a line feed.
            output = subprocess.run(command, cwd=self.root, capture_output=True, check=True).stdout.decode("utf-8")
        except (OSError, subprocess.CalledProcessError) as error:
            raise DiscoveryError(f"cannot list tracked files: {error}") from error
        return [path for path in output.split("\0") if path]

    def _nested_python_files(self, path: str) -> bool:
        file = self.root / path
        if file.name == "pyproject.toml":
            try:
                data = tomllib.loads(file.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError) as error:
                raise DiscoveryError(f"cannot parse {path}: {error}") from error
            return "python_files" in data.get("tool", {}).get("pytest", {}).get("ini_options", {})
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(file, encoding="utf-8")
        except configparser.Error as error:
            raise DiscoveryError(f"cannot parse {path}: {error}") from error
        return any(parser.has_option(name, "python_files") for name in ("pytest", "tool:pytest"))

    def _check_nested(self, python_files: tuple[str, ...]) -> None:
        tracked = self._tracked()
        configs = [path for path in tracked if PurePosixPath(path).name in CONFIG_NAMES and path != "pytest.ini"]
        for config in configs:
            if not self._nested_python_files(config):
                continue
            directory = PurePosixPath(config).parent
            prefix = "" if directory == PurePosixPath(".") else f"{directory}/"
            for path in tracked:
                if path.startswith(prefix) and any(PurePosixPath(path).match(pattern) for pattern in python_files):
                    raise DiscoveryError(
                        f"{config} sets its own python_files, but {path} in its tree matches the root's patterns"
                    )
