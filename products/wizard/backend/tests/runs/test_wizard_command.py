import shlex

import pytest
from unittest.mock import patch

from django.test import override_settings

from syrupy.assertion import SnapshotAssertion
from syrupy.extensions.single_file import SingleFileSnapshotExtension, WriteMode

from products.wizard.backend.logic.workers.commands import build_wizard_command


class CommandSnapshotExtension(SingleFileSnapshotExtension):
    file_extension = "txt"
    _write_mode = WriteMode.TEXT


@pytest.mark.parametrize(
    "region,debug,use_local_wizard_source,program_command,context_mill_version",
    [
        pytest.param("US", False, False, (), None, id="default-us"),
        pytest.param("EU", False, False, ("audit", "web-analytics"), None, id="audit-eu"),
        pytest.param("US", True, False, (), None, id="debug-package"),
        pytest.param("EU", True, True, ("audit", "web-analytics"), None, id="debug-local"),
        pytest.param("US", False, False, (), "1.59.0", id="pinned-context-mill"),
    ],
)
def test_wizard_command(
    snapshot: SnapshotAssertion,
    region: str,
    debug: bool,
    use_local_wizard_source: bool,
    program_command: tuple[str, ...],
    context_mill_version: str | None,
) -> None:
    with (
        override_settings(DEBUG=debug),
        patch("products.wizard.backend.logic.workers.commands.get_instance_region", return_value=region),
    ):
        command = build_wizard_command(
            "/workspace/example user's project",
            7,
            "2.67.0",
            program_command,
            use_local_wizard_source=use_local_wizard_source,
            context_mill_version=context_mill_version,
        )

    script = shlex.split(command)[-1]
    readable_script = script.replace(" && ", "\n")
    assert f"{command}\n\nShell script:\n{readable_script}\n" == snapshot(extension_class=CommandSnapshotExtension)


def test_wizard_command_for_the_discovery_step_and_for_the_picked_project() -> None:
    with patch("products.wizard.backend.logic.workers.commands.get_instance_region", return_value="US"):
        discovery = shlex.split(build_wizard_command("/workspace/repo", 7, "3.1.0", (), discovery_only=True))
        run = shlex.split(
            build_wizard_command("/workspace/repo", 7, "3.1.0", (), project="apps/it's web", reuse_install=True)
        )

    assert discovery[:4] == ["timeout", "-k", "30", "300"]
    assert "--discovery-only --discovery-out /tmp/posthog-wizard-discovery.json" in discovery[-1]
    assert "--project=" not in discovery[-1]
    assert "--project=apps/it's web" in shlex.split(run[-1].replace("{", "").replace("}", "").replace(";", ""))
    assert "--discovery-only" not in run[-1]
    assert run[-1].startswith("{ test -f /tmp/posthog-wizard-package/node_modules/@posthog/wizard/dist/bin.js || { rm")
