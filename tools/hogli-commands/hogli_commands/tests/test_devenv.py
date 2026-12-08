"""Tests for intent-based developer environment system."""

from __future__ import annotations

import os
import sys
import shlex
import shutil
import tempfile
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from unittest import mock

import yaml
from click.testing import CliRunner
from hogli_commands.devenv.cli import dev_regenerate_mprocs
from hogli_commands.devenv.generator import (
    _READY_MARKER,
    TRACKED_MPROCS_FILES,
    DevenvConfig,
    MprocsConfig,
    MprocsGenerator,
    TrackedMprocsFile,
    _build_docker_compose_shell,
    build_docker_compose_command,
    build_e2e_docker_compose_shell,
    build_static_docker_compose_shell,
    load_devenv_config,
    regenerate_mprocs_shell,
)
from hogli_commands.devenv.registry import ProcessRegistry, create_mprocs_registry
from hogli_commands.devenv.resolver import Capability, Intent, IntentMap, IntentResolver, load_intent_map
from hogli_commands.devenv.wizard import _parse_exclude_input
from parameterized import parameterized


class MockRegistry(ProcessRegistry):
    """Mock registry for testing that returns predefined capability→units mappings."""

    def __init__(self, capability_units: dict[str, list[str]], ask_skip: list[str] | None = None):
        self._capability_units = capability_units
        self._ask_skip = ask_skip or []
        # dict[str, Any] since proc configs are heterogeneous
        # (shell: str, capability: str, autostart: bool, ...)
        self._processes: dict[str, dict[str, Any]] = {
            unit: {"shell": f"./bin/start-{unit}", "capability": cap}
            for cap, units in capability_units.items()
            for unit in units
        }

    def get_processes(self) -> dict:
        return {
            name: {"shell": config["shell"], "capability": config["capability"]}
            for name, config in self._processes.items()
        }

    def get_capability_units(self, capability: str) -> list[str]:
        return self._capability_units.get(capability, [])

    def get_all_capabilities(self) -> set[str]:
        return set(self._capability_units.keys())

    def get_process_config(self, name: str) -> dict:
        return self._processes.get(name, {}).copy()

    def get_global_settings(self) -> dict:
        return {"mouse_scroll_speed": 1, "scrollback": 10000}

    def get_ask_skip_processes(self) -> list[str]:
        return self._ask_skip


def create_test_intent_map() -> IntentMap:
    """Create a minimal intent map for testing."""
    return IntentMap(
        version="1.0",
        capabilities={
            "core_infra": Capability(
                name="core_infra",
                description="Core infrastructure",
                requires=[],
            ),
            "event_ingestion": Capability(
                name="event_ingestion",
                description="Event pipeline",
                requires=["core_infra"],
            ),
            "error_symbolication": Capability(
                name="error_symbolication",
                description="Error symbolication",
                requires=["event_ingestion"],
            ),
            "replay_storage": Capability(
                name="replay_storage",
                description="Replay storage",
                requires=["event_ingestion"],
            ),
            "flag_evaluation": Capability(
                name="flag_evaluation",
                description="Feature flags",
                requires=["core_infra"],
            ),
        },
        intents={
            "error_tracking": Intent(
                name="error_tracking",
                description="Error tracking",
                capabilities=["event_ingestion", "error_symbolication"],
            ),
            "session_replay": Intent(
                name="session_replay",
                description="Session replay",
                capabilities=["event_ingestion", "replay_storage"],
            ),
            "feature_flags": Intent(
                name="feature_flags",
                description="Feature flags",
                capabilities=["flag_evaluation"],
            ),
            "product_analytics": Intent(
                name="product_analytics",
                description="Product analytics",
                capabilities=["event_ingestion"],
            ),
        },
        always_required=["backend", "frontend", "docker-compose"],
    )


def create_test_registry() -> MockRegistry:
    """Create a mock registry matching the test intent map."""
    return MockRegistry(
        {
            "core_infra": ["docker-compose", "migrate-postgres"],
            "event_ingestion": ["nodejs", "capture"],
            "error_symbolication": ["cymbal"],
            "replay_storage": ["capture-replay"],
            "flag_evaluation": ["feature-flags"],
        }
    )


class TestSandboxWrapper:
    @staticmethod
    def _wrap(proc: dict[str, Any]) -> dict[str, Any]:
        return MprocsGenerator(MockRegistry({}))._add_sandbox_wrapper(proc)

    def test_wraps_by_default(self, monkeypatch: Any) -> None:
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX", raising=False)
        result = self._wrap({"shell": "./bin/start-backend", "sandbox": True})
        assert result["shell"] == "bin/dev-sandbox ./bin/start-backend"
        assert "sandbox" not in result  # registry-only selector must never leak to phrocs

    def test_disabled_leaves_command_unwrapped(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("POSTHOG_DEV_SANDBOX", "0")
        result = self._wrap({"shell": "./bin/start-backend", "sandbox": True})
        assert result["shell"] == "./bin/start-backend"
        assert "sandbox" not in result

    def test_proc_without_sandbox_flag_not_wrapped(self, monkeypatch: Any) -> None:
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX", raising=False)
        result = self._wrap({"shell": "cargo run --bin x"})
        assert result["shell"] == "cargo run --bin x"
        assert "sandbox" not in result

    def test_temporal_worker_excluded_by_default(self, monkeypatch: Any) -> None:
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX", raising=False)
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX_EXCLUDE", raising=False)
        generator = MprocsGenerator(MockRegistry({}))
        excluded = generator._add_sandbox_wrapper({"shell": "./run-worker", "sandbox": True}, "temporal-worker")
        assert excluded["shell"] == "./run-worker"
        assert "sandbox" not in excluded
        wrapped = generator._add_sandbox_wrapper({"shell": "./bin/start-backend", "sandbox": True}, "backend")
        assert wrapped["shell"] == "bin/dev-sandbox ./bin/start-backend"

    def test_excluded_proc_left_unwrapped(self, monkeypatch: Any) -> None:
        # POSTHOG_DEV_SANDBOX_EXCLUDE is additive on top of the default excludes.
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX", raising=False)
        monkeypatch.setenv("POSTHOG_DEV_SANDBOX_EXCLUDE", "other-proc")
        generator = MprocsGenerator(MockRegistry({}))
        excluded = generator._add_sandbox_wrapper({"shell": "./run-other", "sandbox": True}, "other-proc")
        assert excluded["shell"] == "./run-other"
        assert "sandbox" not in excluded
        wrapped = generator._add_sandbox_wrapper({"shell": "./bin/start-backend", "sandbox": True}, "backend")
        assert wrapped["shell"] == "bin/dev-sandbox ./bin/start-backend"

    def test_docker_gate_runs_outside_sandbox(self, monkeypatch: Any) -> None:
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX", raising=False)
        result = self._wrap({"shell": "bin/wait-for-docker && ./bin/start-backend", "sandbox": True})
        assert result["shell"] == "bin/wait-for-docker && bin/dev-sandbox ./bin/start-backend"

    def test_open_when_ready_runs_outside_sandbox(self, monkeypatch: Any) -> None:
        # The browser-opener is peeled out to run unsandboxed (the OS open path the
        # sandbox denies), and the rest stays sandboxed.
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX", raising=False)
        result = self._wrap(
            {
                "shell": "bin/dev-open-when-ready http://localhost:6006 && pnpm install && pnpm run storybook",
                "sandbox": True,
            }
        )
        assert result["shell"] == (
            "bin/dev-open-when-ready http://localhost:6006 && bin/dev-sandbox "
            + shlex.quote("pnpm install && pnpm run storybook")
        )

    def test_gate_hoisted_from_middle_of_chain(self, monkeypatch: Any) -> None:
        # echo/uv-sync preambles are prepended before the gate, so it is never the
        # leading segment; it must still be peeled out to run unsandboxed.
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX", raising=False)
        result = self._wrap({"shell": "echo hi && bin/wait-for-docker && ./server", "sandbox": True})
        assert result["shell"] == "bin/wait-for-docker && bin/dev-sandbox " + shlex.quote("echo hi && ./server")

    def test_gates_only_command_not_wrapped(self, monkeypatch: Any) -> None:
        # Nothing untrusted to sandbox -> must not emit `bin/dev-sandbox ''` (the
        # wrapper's ${1:?} would reject the empty argument and the service would die).
        monkeypatch.delenv("POSTHOG_DEV_SANDBOX", raising=False)
        result = self._wrap({"shell": "bin/wait-for-docker && bin/wait-for-postgres-tables x", "sandbox": True})
        assert "bin/dev-sandbox" not in result["shell"]
        assert result["shell"] == "bin/wait-for-docker && bin/wait-for-postgres-tables x"


class TestIntentResolver:
    """Test intent resolution logic."""

    @parameterized.expand(
        [
            # (intents, expected_units_subset, description)
            (["error_tracking"], {"cymbal", "nodejs", "capture"}, "error_tracking includes cymbal"),
            (["session_replay"], {"capture-replay", "nodejs", "capture"}, "session_replay includes capture-replay"),
            (["feature_flags"], {"feature-flags"}, "feature_flags includes feature-flags"),
            (["product_analytics"], {"nodejs", "capture"}, "product_analytics includes event pipeline"),
        ]
    )
    def test_resolve_single_intent(self, intents: list[str], expected_subset: set[str], description: str) -> None:
        """Single intent resolves to expected units."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)

        result = resolver.resolve(intents)

        assert expected_subset <= result.units, f"{description}: missing {expected_subset - result.units}"

    def test_resolve_always_includes_required(self) -> None:
        """Resolution always includes always_required units."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)

        result = resolver.resolve(["feature_flags"])

        assert "backend" in result.units
        assert "frontend" in result.units
        assert "docker-compose" in result.units

    def test_resolve_expands_capability_dependencies(self) -> None:
        """Capabilities transitively expand their dependencies."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)

        # error_tracking requires error_symbolication which requires event_ingestion
        # which requires core_infra
        result = resolver.resolve(["error_tracking"])

        # Should include core_infra units (docker-compose, migrate-postgres)
        assert "docker-compose" in result.units
        assert "migrate-postgres" in result.units
        # Should include event_ingestion units
        assert "nodejs" in result.units
        assert "capture" in result.units
        # Should include error_symbolication units
        assert "cymbal" in result.units

    def test_resolve_multiple_intents_unions_units(self) -> None:
        """Multiple intents union their required units."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)

        result = resolver.resolve(["error_tracking", "session_replay"])

        # Should have units from both
        assert "cymbal" in result.units  # error_tracking
        assert "capture-replay" in result.units  # session_replay

    @parameterized.expand(
        [
            (["storybook"], [], {"storybook"}, "include adds units"),
            ([], ["nodejs"], set(), "exclude removes units"),
        ]
    )
    def test_resolve_with_overrides(
        self,
        include: list[str],
        exclude: list[str],
        expected_diff: set[str],
        description: str,
    ) -> None:
        """Overrides modify the resolved units."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)

        result = resolver.resolve(
            ["product_analytics"],
            include_units=include,
            exclude_units=exclude,
        )

        if include:
            assert expected_diff <= result.units, f"{description}"
        if exclude:
            assert not (expected_diff & result.units), f"{description}"

    @parameterized.expand(
        [
            (["nodejs"], []),
            (["nodejs", "ingestion"], ["ingestion"]),
        ]
    )
    def test_resolve_reports_excluded_units_that_do_not_exist(
        self, exclude: list[str], expected_unknown: list[str]
    ) -> None:
        resolver = IntentResolver(create_test_intent_map(), create_test_registry())

        result = resolver.resolve(["product_analytics"], exclude_units=exclude)

        assert result.unknown_excluded_units == expected_unknown

    def test_resolve_unknown_intent_raises(self) -> None:
        """Unknown intent raises ValueError."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)

        with pytest.raises(ValueError, match="Unknown intent"):
            resolver.resolve(["nonexistent"])

    def test_explain_resolution_includes_all_sections(self) -> None:
        """Explanation includes intents, capabilities, and units."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)

        result = resolver.resolve(["error_tracking"])
        explanation = resolver.explain_resolution(result)

        assert "error_tracking" in explanation
        assert "error_symbolication" in explanation
        assert "cymbal" in explanation


class TestDockerProfiles:
    """Test docker profile resolution."""

    def test_capability_with_docker_profile(self) -> None:
        """Capability with docker_profiles includes them in resolution."""
        intent_map = IntentMap(
            version="1.0",
            capabilities={
                "core_infra": Capability(
                    name="core_infra",
                    description="Core",
                    docker_profiles=[],
                ),
                "temporal_workflows": Capability(
                    name="temporal_workflows",
                    description="Temporal",
                    requires=["core_infra"],
                    docker_profiles=["temporal"],
                ),
            },
            intents={
                "data_warehouse": Intent(
                    name="data_warehouse",
                    description="Data warehouse",
                    capabilities=["temporal_workflows"],
                ),
            },
            always_required=[],
        )
        registry = MockRegistry(
            {
                "core_infra": [],
                "temporal_workflows": ["temporal-worker"],
            }
        )
        resolver = IntentResolver(intent_map, registry)

        result = resolver.resolve(["data_warehouse"])

        assert "temporal" in result.docker_profiles

    def test_multiple_capabilities_aggregate_profiles(self) -> None:
        """Multiple capabilities aggregate their docker profiles."""
        intent_map = IntentMap(
            version="1.0",
            capabilities={
                "core_infra": Capability(
                    name="core_infra",
                    description="Core",
                    docker_profiles=[],
                ),
                "replay_storage": Capability(
                    name="replay_storage",
                    description="Replay",
                    requires=["core_infra"],
                    docker_profiles=["replay"],
                ),
                "observability": Capability(
                    name="observability",
                    description="Observability",
                    requires=["core_infra"],
                    docker_profiles=["observability"],
                ),
            },
            intents={
                "session_replay": Intent(
                    name="session_replay",
                    description="Session replay",
                    capabilities=["replay_storage"],
                ),
            },
            always_required=[],
        )
        registry = MockRegistry(
            {
                "core_infra": [],
                "replay_storage": [],
                "observability": [],
            }
        )
        resolver = IntentResolver(intent_map, registry)

        result = resolver.resolve(["session_replay"], include_capabilities=["observability"])

        assert "replay" in result.docker_profiles
        assert "observability" in result.docker_profiles

    def test_no_profiles_returns_empty_set(self) -> None:
        """Resolution without docker profiles returns empty set."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)

        result = resolver.resolve(["product_analytics"])

        assert result.docker_profiles == set()

    def test_real_intent_map_resolves_docker_profiles(self) -> None:
        """Real intent map resolves docker profiles for relevant intents."""
        intent_map = load_intent_map()
        registry = create_mprocs_registry()
        resolver = IntentResolver(intent_map, registry)

        # data_warehouse needs temporal
        result = resolver.resolve(["data_warehouse"])
        assert "temporal" in result.docker_profiles

        # session_replay needs dynamodb, for the recording ingestion consumer
        result = resolver.resolve(["session_replay"])
        assert "dynamodb" in result.docker_profiles


class TestDockerComposeProjectName:
    """Test project-name selection in the generated docker compose command."""

    def test_defaults_to_posthog_when_unset(self, monkeypatch: Any) -> None:
        monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)

        cmd = build_docker_compose_command([])

        assert "-p posthog " in cmd

    def test_defaults_to_posthog_when_empty(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("COMPOSE_PROJECT_NAME", "")

        cmd = build_docker_compose_command([])

        assert "-p posthog " in cmd

    @parameterized.expand(
        [
            ("plain name", "posthog-worktree", "posthog-worktree"),
            ("value with a space", "posthog dev", "posthog dev"),
            ("value with shell metacharacters", "posthog; rm -rf /", "posthog; rm -rf /"),
        ]
    )
    def test_project_name_from_env_is_shell_quoted(self, _name: str, env_value: str, expected_value: str) -> None:
        with mock.patch.dict(os.environ, {"COMPOSE_PROJECT_NAME": env_value}):
            cmd = build_docker_compose_command([])

        # The quoted project name must round-trip through shlex.split as a single token,
        # proving it can't be split into extra shell arguments or inject shell syntax.
        tokens = shlex.split(cmd)
        assert tokens[tokens.index("-p") + 1] == expected_value


class TestMprocsDockerComposeShellSync:
    """Each checked-in file's shell must equal its generator function's output, and
    regenerating a drifted copy must rewrite only that one line."""

    @parameterized.expand([(t.name, t) for t in TRACKED_MPROCS_FILES])
    def test_checked_in_file_matches_generator_output(self, _name: str, target: TrackedMprocsFile) -> None:
        proc = create_mprocs_registry(target.path).get_processes()["docker-compose"]

        assert proc.shell == target.build_shell()
        assert proc.config["ready_pattern"] == _READY_MARKER

    @parameterized.expand([(t.name, t) for t in TRACKED_MPROCS_FILES])
    def test_regenerate_rewrites_a_drifted_file_and_only_that_line(self, _name: str, target: TrackedMprocsFile) -> None:
        real_path = target.path
        original = real_path.read_text()
        current_shell = create_mprocs_registry(real_path).get_processes()["docker-compose"].shell
        drifted_shell = current_shell.replace("docker-compose ready", "DRIFTED")
        with tempfile.TemporaryDirectory() as tmp:
            drifted_path = Path(tmp) / "mprocs.yaml"
            drifted_path.write_text(original.replace(current_shell, drifted_shell))

            was_rewritten = regenerate_mprocs_shell(drifted_path, target.build_shell())

            assert was_rewritten is True
            assert drifted_path.read_text() == original


class TestRegenerateMprocsCheckFlag:
    """--check backs ci:preflight's verify step, so it must report staleness without writing."""

    def test_passes_without_writing_when_up_to_date(self) -> None:
        originals = {target.path: target.path.read_text() for target in TRACKED_MPROCS_FILES}

        result = CliRunner().invoke(dev_regenerate_mprocs, ["--check"])

        assert result.exit_code == 0
        assert "up to date" in result.output
        assert all(path.read_text() == text for path, text in originals.items())

    def test_fails_without_writing_when_stale(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        static_target = TRACKED_MPROCS_FILES[0]
        original = static_target.path.read_text()
        drifted_path = tmp_path / "mprocs.yaml"
        drifted_path.write_text(original.replace(static_target.build_shell(), "echo drifted"))
        drifted_text = drifted_path.read_text()
        patched_targets = [replace(static_target, path=drifted_path), *TRACKED_MPROCS_FILES[1:]]
        monkeypatch.setattr("hogli_commands.devenv.cli.TRACKED_MPROCS_FILES", patched_targets)

        result = CliRunner().invoke(dev_regenerate_mprocs, ["--check"])

        assert result.exit_code == 1
        assert str(drifted_path) in result.output
        assert drifted_path.read_text() == drifted_text


class TestDockerComposeShellBehavior:
    """The static and e2e shells must only report ready after `docker compose up`
    (and, for e2e, the personhog step) succeeds, and must never invoke docker at
    all when POSTHOG_SANDBOX=1 (e2e never sandboxes, so it has no such case).

    The failing-`up` cases specifically guard the `exit 1` in the static shell's
    `up_cmd || { fail_cmd; exit 1; }`: drop it and the `{ ...; }` group exits 0,
    the `||` is satisfied, and the ready marker fires even though `up` failed —
    every dependent proc then starts against a dead stack."""

    def test_generated_shell_delegates_to_the_shared_docker_compose_helper(self) -> None:
        # The hogli-generated shell shares its up/logs/sandbox-guard logic with the
        # static one via _build_docker_compose_shell, so its branching behavior is
        # already covered below; this just guards against that delegation being
        # replaced with a reimplementation that drifts.
        generated = MprocsGenerator(MockRegistry({}))._generate_docker_compose_config({}, [])["shell"]

        assert generated.endswith(_build_docker_compose_shell([]))

    _SHELL_BUILDERS = {"static": build_static_docker_compose_shell, "e2e": build_e2e_docker_compose_shell}

    @classmethod
    def _shell(cls, source: str) -> str:
        return cls._SHELL_BUILDERS[source]()

    @staticmethod
    def _run_shell(
        shell: str, up_exit: int, personhog_exit: int = 0, *, sandbox: bool
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            fake_docker = Path(tmp) / "docker"
            fake_docker.write_text(
                f'#!/bin/sh\ncase "$*" in *personhog*) exit {personhog_exit};; *" up "*) exit {up_exit};; esac\nexit 0\n'
            )
            fake_docker.chmod(0o755)
            fake_sleep = Path(tmp) / "sleep"
            fake_sleep.write_text("#!/bin/sh\nexit 0\n")
            fake_sleep.chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}
            if sandbox:
                env["POSTHOG_SANDBOX"] = "1"
            else:
                env.pop("POSTHOG_SANDBOX", None)
            return subprocess.run(
                ["bash", "-c", shell], env=env, capture_output=True, text=True, timeout=10, check=False
            )

    @parameterized.expand(
        [
            ("static", False, 0, 0, True),
            ("static", False, 1, 0, False),
            ("static", True, 1, 0, True),
            ("e2e", False, 0, 0, True),
            ("e2e", False, 0, 1, False),
        ]
    )
    def test_ready_marker_tracks_up_result_unless_sandboxed(
        self, source: str, sandbox: bool, up_exit: int, personhog_exit: int, expect_ready: bool
    ) -> None:
        # Sandbox cases pass up_exit=1 and still expect ready, proving docker's `up`
        # call is never reached once POSTHOG_SANDBOX=1 short-circuits the shell. The
        # e2e personhog_exit=1 case proves a failed personhog step (its own `&&` in
        # the chain) blocks ready too, not just a failed main `up`.
        result = self._run_shell(self._shell(source), up_exit, personhog_exit, sandbox=sandbox)

        assert ("docker-compose ready" in result.stdout) == expect_ready
        assert (result.returncode == 0) == expect_ready


class TestIntentMapLoading:
    """Test intent map loading from YAML."""

    def test_load_real_intent_map(self) -> None:
        """Can load the real intent-map.yaml from the repo."""
        intent_map = load_intent_map()

        assert intent_map.version == "1.0"
        assert len(intent_map.intents) > 0
        assert len(intent_map.capabilities) > 0

    def test_real_intent_map_has_key_intents(self) -> None:
        """Real intent map includes key product intents."""
        intent_map = load_intent_map()

        key_intents = ["error_tracking", "session_replay", "product_analytics", "feature_flags"]
        for intent in key_intents:
            assert intent in intent_map.intents, f"Missing intent: {intent}"

    def test_real_intent_map_resolves_without_errors(self) -> None:
        """All intents in real map resolve successfully."""
        intent_map = load_intent_map()
        registry = create_mprocs_registry()
        resolver = IntentResolver(intent_map, registry)

        for intent_name in intent_map.intents:
            # Should not raise
            result = resolver.resolve([intent_name])
            # Django deletes persons through the leader, so every stack starts all of personhog.
            assert set(registry.get_capability_units("personhog")) <= result.units, intent_name

    def test_real_intent_map_has_docker_profiles(self) -> None:
        """Real intent map capabilities have docker_profiles defined."""
        intent_map = load_intent_map()

        # Check that capabilities with docker services have profiles
        assert intent_map.capabilities["temporal_workflows"].docker_profiles == ["temporal"]
        assert intent_map.capabilities["observability"].docker_profiles == ["observability"]
        assert intent_map.capabilities["dev_tools"].docker_profiles == ["dev_tools"]


class TestMprocsRegistry:
    """Test MprocsRegistry reads capability from mprocs.yaml."""

    def test_registry_loads_capabilities(self) -> None:
        """Registry correctly maps processes to capabilities."""
        registry = create_mprocs_registry()

        # Check some known mappings
        assert "cymbal" in registry.get_capability_units("error_symbolication")
        assert "capture" in registry.get_capability_units("event_ingestion")
        assert "nodejs" in registry.get_capability_units("event_ingestion")
        assert "temporal-worker" in registry.get_capability_units("temporal_workflows")

    def test_registry_get_all_capabilities(self) -> None:
        """Registry returns all declared capabilities."""
        registry = create_mprocs_registry()
        capabilities = registry.get_all_capabilities()

        assert "core_infra" in capabilities
        assert "event_ingestion" in capabilities
        assert "error_symbolication" in capabilities

    def test_registry_get_process_config(self) -> None:
        """Registry returns process config for generation."""
        registry = create_mprocs_registry()
        config = registry.get_process_config("backend")

        assert "shell" in config
        assert "start-backend" in config["shell"]

    def test_all_declared_capabilities_are_defined(self) -> None:
        """Every proc-declared capability must exist in intent-map.yaml; orphans raise ValueError on resolution."""
        registry = create_mprocs_registry()
        intent_map = load_intent_map()

        orphans = registry.get_all_capabilities() - set(intent_map.capabilities)

        assert not orphans, f"procs declare capabilities not defined in intent-map.yaml: {orphans}"

    def test_default_group_is_an_enabled_grouping_dimension(self) -> None:
        """The sidebar starts grouped by default, and default_group must name a real dimension."""
        settings = create_mprocs_registry().get_global_settings()

        default_group = settings.get("default_group")
        assert default_group, "default_group must be set so the sidebar starts grouped"
        assert default_group in settings.get("group_order", {}), (
            "default_group must be a configured group_order dimension"
        )


class TestDevenvConfig:
    """Test DevenvConfig data class."""

    def test_config_model_dump_minimal(self) -> None:
        """Minimal config converts to dict cleanly."""
        config = DevenvConfig(intents=["error_tracking"])

        data = config.model_dump(exclude_defaults=True)

        assert data["intents"] == ["error_tracking"]
        assert "exclude_units" not in data  # Empty lists not included

    def test_config_model_dump_with_overrides(self) -> None:
        """Config with overrides includes them."""
        config = DevenvConfig(
            intents=["error_tracking"],
            exclude_units=["typegen"],
        )

        data = config.model_dump(exclude_defaults=True)

        assert data["intents"] == ["error_tracking"]
        assert data["exclude_units"] == ["typegen"]

    def test_config_model_validate_roundtrip(self) -> None:
        """Config survives dict roundtrip via Pydantic."""
        original = DevenvConfig(
            intents=["error_tracking", "session_replay"],
            exclude_units=["dagster", "typegen"],
        )

        data = original.model_dump()
        restored = DevenvConfig.model_validate(data)

        assert restored.intents == original.intents
        assert restored.exclude_units == original.exclude_units


class TestMprocsConfigSerialization:
    """Test MprocsConfig.to_yaml_dict output."""

    def test_default_group_emitted_when_set(self) -> None:
        result = MprocsConfig(procs={}, default_group="layer").to_yaml_dict()
        assert result["default_group"] == "layer"

    def test_default_group_omitted_when_empty(self) -> None:
        result = MprocsConfig(procs={}).to_yaml_dict()
        assert "default_group" not in result

    def test_generator_propagates_default_group_from_registry(self) -> None:
        """default_group set in the registry's global settings reaches the generated config."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()

        def mock_get_global_settings(self):
            return {"default_group": "layer", "group_order": {"layer": ["A"]}}

        registry.get_global_settings = mock_get_global_settings.__get__(registry, type(registry))  # type: ignore

        resolved = IntentResolver(intent_map, registry).resolve(["error_tracking"])
        config = MprocsGenerator(registry).generate(resolved)

        assert config.default_group == "layer"
        assert config.to_yaml_dict()["default_group"] == "layer"


class TestConfigPersistence:
    """Test config persistence via generated mprocs.yaml."""

    def test_save_and_load_config(self) -> None:
        """Config can be saved and loaded via generated mprocs.yaml."""
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = Path(tmpdir) / "mprocs.yaml"
            config = DevenvConfig(intents=["error_tracking"])
            registry = create_test_registry()
            intent_map = create_test_intent_map()
            resolver = IntentResolver(intent_map, registry)

            resolved = resolver.resolve(config.intents)
            generator = MprocsGenerator(registry)
            generator.generate_and_save(resolved, output_path, config)

            loaded = load_devenv_config(output_path)
            assert loaded is not None
            assert loaded.intents == ["error_tracking"]

    def test_load_nonexistent_config(self) -> None:
        """Loading nonexistent config returns None."""
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = Path(tmpdir) / "nonexistent.yaml"

            loaded = load_devenv_config(output_path)

            assert loaded is None


class TestInfoProcess:
    """Test info process generation."""

    def _generate_with_intents(self, intents: list[str]) -> dict[str, dict]:
        """Helper to generate mprocs config and return the procs dict."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(intents)
        generator = MprocsGenerator(registry)
        config = generator.generate(resolved)
        return config.procs

    def test_info_process_always_present(self) -> None:
        """Generated config always contains info process regardless of intents."""
        procs = self._generate_with_intents(["feature_flags"])
        assert "info" in procs

    def test_info_process_is_first(self) -> None:
        """Info process is the first entry in the procs dict."""
        procs = self._generate_with_intents(["error_tracking"])
        assert next(iter(procs.keys())) == "info"

    @parameterized.expand(
        [
            (["error_tracking"], {"error_tracking"}),
            (["error_tracking", "session_replay"], {"error_tracking", "session_replay"}),
            (["feature_flags"], {"feature_flags"}),
        ]
    )
    def test_info_process_includes_product_names(self, intents: list[str], expected_products: set[str]) -> None:
        """Info process shell includes product names."""
        procs = self._generate_with_intents(intents)
        shell = procs["info"]["shell"]
        for product in expected_products:
            assert product in shell

    @parameterized.expand(
        [
            ("default_macos", {}, "darwin", True, r"\033[32mon"),
            ("explicit_enabled_macos", {"POSTHOG_DEV_SANDBOX": "1"}, "darwin", True, r"\033[32mon"),
            ("disabled_explicit", {"POSTHOG_DEV_SANDBOX": "0"}, "darwin", True, "POSTHOG_DEV_SANDBOX=0"),
            ("default_unsupported", {}, "linux", False, "unsupported"),
        ]
    )
    def test_info_process_shows_sandbox_status(
        self,
        _name: str,
        env: dict[str, str],
        platform: str,
        has_sandbox_exec: bool,
        expected_substring: str,
    ) -> None:
        which_result = "/usr/bin/sandbox-exec" if has_sandbox_exec else None
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(sys, "platform", platform),
            mock.patch.object(shutil, "which", return_value=which_result),
        ):
            if "POSTHOG_DEV_SANDBOX" not in env:
                os.environ.pop("POSTHOG_DEV_SANDBOX", None)
            shell = self._generate_with_intents(["feature_flags"])["info"]["shell"]
        assert "Sandbox:" in shell
        assert expected_substring in shell

    def test_info_process_includes_process_count(self) -> None:
        """Info process shell includes the active process count."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(["error_tracking"])
        expected_count = len(resolved.units)

        generator = MprocsGenerator(registry)
        config = generator.generate(resolved)

        shell = config.procs["info"]["shell"]
        assert f"{expected_count} active" in shell

    def test_info_process_reads_news_at_runtime(self) -> None:
        """Info process shell fetches news from master with local fallback."""
        procs = self._generate_with_intents(["feature_flags"])
        shell = procs["info"]["shell"]

        assert "raw.githubusercontent.com/posthog/posthog/master/devenv/news.txt" in shell
        assert "cat devenv/news.txt" in shell  # local fallback
        assert "News:" in shell

    def test_info_process_includes_commands(self) -> None:
        """Info process shell includes useful commands."""
        procs = self._generate_with_intents(["feature_flags"])
        shell = procs["info"]["shell"]

        assert "hogli dev:setup" in shell
        assert "hogli dev:explain" in shell

    def test_info_process_includes_path_and_secrets(self) -> None:
        """Info process shell surfaces repo path and secrets source live."""
        procs = self._generate_with_intents(["feature_flags"])
        shell = procs["info"]["shell"]

        assert "Path:" in shell
        assert "${REPOSITORY_ROOT:-$PWD}" in shell

        assert "Secrets:" in shell
        assert "_POSTHOG_OP_RESOLVED" in shell
        assert "1Password" in shell
        assert "local .env files" in shell


def _generated_product_analytics_procs() -> dict[str, Any]:
    registry = create_mprocs_registry()
    resolved = IntentResolver(load_intent_map(), registry).resolve(["product_analytics"])
    return MprocsGenerator(registry).generate(resolved).procs


def _checked_in_e2e_procs() -> dict[str, Any]:
    e2e = next(t for t in TRACKED_MPROCS_FILES if t.name == "bin/mprocs-e2e.yaml")
    return yaml.safe_load(e2e.path.read_text())["procs"]


class TestMprocsGeneratorRegression:
    """Regression tests for generator behavior with the real intent map."""

    def test_desktop_and_task_worker_share_local_skill_default(self) -> None:
        registry = create_mprocs_registry()
        resolved = IntentResolver(load_intent_map(), registry).resolve(["desktop"])
        config = MprocsGenerator(registry).generate(resolved)
        for name in ["desktop", "temporal-worker"]:
            assert 'export POSTHOG_DESKTOP_SKILLS="${POSTHOG_DESKTOP_SKILLS:-local}"' in config.procs[name]["shell"]
        assert "POSTHOG_DESKTOP_SKILLS" not in config.procs["backend"]["shell"]

    def test_connector_gateway_is_opt_in(self) -> None:
        registry = create_mprocs_registry()
        intent_map = load_intent_map()
        gateway_procs = set(registry.get_capability_units("connector_gateway"))
        assert gateway_procs == {"connector-gateway-worker", "connector-gateway-router"}

        for intent_name in intent_map.intents:
            resolved = IntentResolver(intent_map, registry).resolve([intent_name])
            config = MprocsGenerator(registry).generate(resolved)
            if intent_name == "connector_gateway":
                assert gateway_procs <= set(config.procs)
                for proc_name in gateway_procs:
                    assert "INSECURE_DEV" not in config.procs[proc_name]["shell"]
                    assert "TLS" not in config.procs[proc_name]["shell"]
                assert "bin/connector-gateway-dev-env" in config.procs["backend"]["shell"]
            else:
                assert not gateway_procs & set(config.procs), intent_name
                assert "connector-gateway" not in config.procs["backend"]["shell"], intent_name

    @parameterized.expand(
        [
            ("defaults", {}, "local-dev-connector-gateway-jwt-secret", "grpc://127.0.0.1:{port}"),
            (
                "operator_values_win",
                {"CONNECTOR_GATEWAY_JWT_SECRETS": "another-key", "CONNECTOR_GATEWAY_URL": "grpc://example.test:1"},
                "another-key",
                "grpc://example.test:1",
            ),
        ]
    )
    def test_connector_gateway_dev_env_exports_only_what_web_needs(
        self, _name: str, preset: dict[str, str], expected_key: str, expected_url: str
    ) -> None:
        env_file = Path(__file__).resolve().parents[4] / "bin" / "connector-gateway-dev-env"
        script = f'. {shlex.quote(str(env_file))} && echo "port=$CONNECTOR_GATEWAY_ROUTER_PORT" && env'
        output = subprocess.run(
            ["bash", "-c", script], env=preset, capture_output=True, text=True, check=True
        ).stdout.splitlines()
        values = dict(line.split("=", 1) for line in output if "=" in line)

        gateway_env = {name: value for name, value in values.items() if name.startswith("CONNECTOR_GATEWAY_")}
        assert gateway_env == {
            "CONNECTOR_GATEWAY_JWT_SECRETS": expected_key,
            "CONNECTOR_GATEWAY_URL": expected_url.format(port=values["port"]),
        }
        if not preset:
            assert len(gateway_env["CONNECTOR_GATEWAY_JWT_SECRETS"]) >= 32

    @parameterized.expand([(name,) for name in load_intent_map().intents])
    def test_nodejs_cdp_brings_cyclotron_migrations(self, intent_name: str) -> None:
        """CDP capability groups run CyclotronV2 workers that need cyclotron_jobs to exist."""
        resolved = IntentResolver(load_intent_map(), create_mprocs_registry()).resolve([intent_name])

        if resolved.capabilities & {"nodejs_cdp", "nodejs_cdp_workflows"}:
            assert "migrate-cyclotron" in resolved.units

    def test_product_analytics_keeps_native_core_services(self) -> None:
        intent_map = load_intent_map()
        registry = create_mprocs_registry()
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(["product_analytics"])
        config = MprocsGenerator(registry).generate(resolved)

        assert "capture" in resolved.units
        assert "capture" in config.procs
        assert "usage-ingestion" in config.procs
        assert "feature-flags" in config.procs
        assert "property-defs-rs" in config.procs
        assert "docker-compose" in config.procs

    @parameterized.expand(
        [
            ("generated", _generated_product_analytics_procs, {"capture", "migrate-postgres", "personhog-router"}),
            ("e2e", _checked_in_e2e_procs, {"backend", "celery-worker"}),
        ]
    )
    def test_docker_gated_procs_start_after_docker_compose(
        self, _name: str, load_procs: Callable[[], dict[str, Any]], expected_gated: set[str]
    ) -> None:
        procs = load_procs()

        gated = {name for name, proc in procs.items() if "bin/wait-for-docker" in proc["shell"]}
        assert expected_gated <= gated
        assert {name for name, proc in procs.items() if "docker-compose" in proc.get("depends_on", [])} == gated

    def test_docker_gate_keeps_a_declared_dependency(self) -> None:
        registry = create_test_registry()
        registry._processes["capture"].update(
            shell="bin/wait-for-docker && ./bin/start-capture", depends_on=["migrate-postgres"]
        )
        resolved = IntentResolver(create_test_intent_map(), registry).resolve(["error_tracking"])

        procs = MprocsGenerator(registry).generate(resolved).procs

        assert procs["capture"]["depends_on"] == ["migrate-postgres", "docker-compose"]


class TestMprocsGeneratorPreservesCapability:
    """Generated procs retain `capability:` so phrocs can group by capability.

    phrocs copies ProcConfig.Capability into Groups["capability"] at load
    time; the generator must therefore pass the field through.
    """

    def test_capability_preserved_in_generated_procs(self) -> None:
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(["session_replay"])
        config = MprocsGenerator(registry).generate(resolved)

        # Spot-check procs from different capabilities
        assert config.procs["capture"].get("capability") == "event_ingestion"
        assert config.procs["capture-replay"].get("capability") == "replay_storage"
        assert config.procs["docker-compose"].get("capability") == "core_infra"

    def test_always_required_without_capability_gets_synthetic_bucket(self) -> None:
        """Procs in always_required that don't declare a capability get "always_required"."""
        intent_map = create_test_intent_map()  # always_required = [backend, frontend, docker-compose]
        registry = create_test_registry()
        # Register backend/frontend without a capability (they're the app itself)
        registry._processes["backend"] = {"shell": "./bin/start-backend", "capability": ""}
        registry._processes["frontend"] = {"shell": "./bin/start-frontend", "capability": ""}
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(["product_analytics"])
        config = MprocsGenerator(registry).generate(resolved)

        assert config.procs["backend"].get("capability") == "always_required"
        assert config.procs["frontend"].get("capability") == "always_required"
        # docker-compose has a real capability; synthetic bucket must not overwrite it
        assert config.procs["docker-compose"].get("capability") == "core_infra"

    def test_manual_start_without_capability_gets_tools_bucket(self) -> None:
        """Procs with autostart: false and no capability get "tools"."""
        intent_map = create_test_intent_map()
        registry = create_test_registry()
        # Manual-start tool: no capability, autostart: false, not in always_required
        registry._processes["storybook"] = {
            "shell": "pnpm storybook",
            "capability": "",
            "autostart": False,
        }
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(["product_analytics"])
        config = MprocsGenerator(registry).generate(resolved)

        assert "storybook" in config.procs
        assert config.procs["storybook"].get("capability") == "tools"

    def test_always_required_wins_over_manual_start(self) -> None:
        """A proc that is both always_required and autostart: false (e.g. typegen)
        goes to the "always_required" bucket, not "tools"."""
        intent_map = create_test_intent_map()
        intent_map.always_required = [*intent_map.always_required, "typegen"]
        registry = create_test_registry()
        registry._processes["typegen"] = {
            "shell": "pnpm typegen:watch",
            "capability": "",
            "autostart": False,
        }
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(["product_analytics"])
        config = MprocsGenerator(registry).generate(resolved)

        assert config.procs["typegen"].get("capability") == "always_required"

    def test_capability_survives_yaml_round_trip(self, tmp_path: Path) -> None:
        """End-to-end check: generator output -> YAML file -> parse.

        phrocs' Go-side inference (inferGroupFromCapability) relies on the
        `capability:` field being present on each emitted proc. This test
        catches regressions where the generator, yaml.dump, or MprocsConfig
        serialization silently drops the field somewhere in the pipeline.
        The Go side has its own tests that the field, once present in YAML,
        is copied into Groups["capability"].
        """
        # Use the real intent-map and registry so we exercise the live wiring,
        # including the synthetic always_required/tools buckets.
        intent_map = load_intent_map()
        registry = create_mprocs_registry()
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(["product_analytics"])
        config = MprocsGenerator(registry).generate(resolved)

        out = tmp_path / "mprocs.yaml"
        MprocsGenerator(registry).save(config, out)

        with open(out) as f:
            data = yaml.safe_load(f)

        # Every proc in the output (except info, which is pinned by YAML) must
        # carry a non-empty capability so the capability dimension has content.
        missing = [name for name, cfg in data["procs"].items() if name != "info" and not cfg.get("capability")]
        assert not missing, f"procs missing capability in serialized YAML: {missing}"

        # Spot-check the three flavors: real, always_required, tools.
        assert data["procs"]["capture"]["capability"] == "event_ingestion"
        assert data["procs"]["backend"]["capability"] == "always_required"
        assert data["procs"]["storybook"]["capability"] == "tools"


class TestPersonhogEnvInjection:
    """Test that personhog env vars are injected into backend when capability is active."""

    def _make_fixtures(self, *, with_personhog: bool):
        capabilities = {
            "core_infra": Capability(name="core_infra", description="Core", requires=[]),
            "flag_evaluation": Capability(name="flag_evaluation", description="Flags", requires=["core_infra"]),
        }
        intents = {
            "feature_flags": Intent(name="feature_flags", description="Flags", capabilities=["flag_evaluation"]),
        }
        capability_units = {
            "core_infra": ["docker-compose"],
            "flag_evaluation": ["feature-flags"],
        }

        if with_personhog:
            capabilities["personhog"] = Capability(name="personhog", description="PersonHog", requires=["core_infra"])
            intents["personhog"] = Intent(name="personhog", description="PersonHog", capabilities=["personhog"])
            capability_units["personhog"] = ["personhog-replica", "personhog-router"]

        intent_map = IntentMap(
            version="1.0",
            capabilities=capabilities,
            intents=intents,
            always_required=["backend", "nodejs"],
        )
        registry = MockRegistry(capability_units)
        registry._processes["backend"] = {"shell": "./bin/start-backend", "capability": ""}
        registry._processes["nodejs"] = {"shell": "./bin/posthog-node", "capability": "event_ingestion"}
        return intent_map, registry

    @parameterized.expand(
        [
            (True, ["personhog"], True),
            (False, ["feature_flags"], False),
        ]
    )
    def test_personhog_env_injection(
        self,
        with_personhog: bool,
        intents: list[str],
        should_inject: bool,
    ) -> None:
        intent_map, registry = self._make_fixtures(with_personhog=with_personhog)
        resolver = IntentResolver(intent_map, registry)
        resolved = resolver.resolve(intents)
        config = MprocsGenerator(registry).generate(resolved)

        for proc_name in ["backend", "nodejs"]:
            if proc_name not in config.procs:
                continue
            shell = config.procs[proc_name]["shell"]
            if should_inject:
                assert "PERSONHOG_ADDR" in shell, f"PERSONHOG_ADDR should be in {proc_name} shell"
            else:
                assert "PERSONHOG_ADDR" not in shell, f"PERSONHOG_ADDR should not be in {proc_name} shell"


class TestParseExcludeInput:
    """The 'Units to exclude' prompt accepts numbers and/or names."""

    UNITS = ["backend", "docker-compose", "feature-flags", "frontend", "migrate-postgres"]

    @parameterized.expand(
        [
            ("3", ["feature-flags"], []),
            ("feature-flags", ["feature-flags"], []),
            ("1,3", ["backend", "feature-flags"], []),
            ("1, feature-flags", ["backend", "feature-flags"], []),
            ("  3  ,  1  ", ["feature-flags", "backend"], []),
            ("", [], []),
            ("   ", [], []),
            ("  ,  ,  ", [], []),
            ("99", [], [99]),
            ("99, feature-flags", ["feature-flags"], [99]),
            ("1, backend", ["backend", "backend"], []),
            ("²", ["²"], []),
        ]
    )
    def test_parse(self, raw: str, expected_excluded: list[str], expected_out_of_range: list[int]) -> None:
        excluded, out_of_range = _parse_exclude_input(raw, self.UNITS)
        assert excluded == expected_excluded
        assert out_of_range == expected_out_of_range
