import os
import tempfile
import subprocess
from pathlib import Path

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.api.event_definition_generators.golang import GO_SDK_IMPORT_PATHS, GoSDK

from products.event_definitions.backend.facade.testing import set_definition_metadata
from products.event_definitions.backend.models import (
    EventDefinition,
    EventSchema,
    SchemaPropertyGroup,
    SchemaPropertyGroupProperty,
)


class TestGolangGeneratorAPI(APIBaseTest):
    """Test the API endpoint integration"""

    def setUp(self):
        super().setUp()
        self.event_def_1 = EventDefinition.objects.create(team=self.team, project=self.project, name="file_downloaded")
        self.prop_group_1 = SchemaPropertyGroup.objects.create(
            team=self.team, project=self.project, name="File Download Properties"
        )
        SchemaPropertyGroupProperty.objects.create(
            property_group=self.prop_group_1,
            name="file_name",
            property_type="String",
            is_required=True,
        )
        SchemaPropertyGroupProperty.objects.create(
            property_group=self.prop_group_1,
            name="file_size",
            property_type="Numeric",
            is_required=True,
        )
        SchemaPropertyGroupProperty.objects.create(
            property_group=self.prop_group_1,
            name="downloaded_at",
            property_type="DateTime",
            is_required=True,
        )
        SchemaPropertyGroupProperty.objects.create(
            property_group=self.prop_group_1,
            name="file_extension",
            property_type="String",
            is_required=False,
        )
        EventSchema.objects.create(event_definition=self.event_def_1, property_group=self.prop_group_1)

        self.event_def_2 = EventDefinition.objects.create(team=self.team, project=self.project, name="user_signed_up")
        self.prop_group_2 = SchemaPropertyGroup.objects.create(
            team=self.team, project=self.project, name="User Signup Properties"
        )
        SchemaPropertyGroupProperty.objects.create(
            property_group=self.prop_group_2,
            name="email",
            property_type="String",
            is_required=True,
        )
        SchemaPropertyGroupProperty.objects.create(
            property_group=self.prop_group_2,
            name="plan",
            property_type="String",
            is_required=True,
        )
        EventSchema.objects.create(event_definition=self.event_def_2, property_group=self.prop_group_2)

    @patch("posthog.api.event_definition_generators.base.report_user_action")
    def test_golang_endpoint_success(self, mock_report):
        """Test that the golang endpoint returns valid code"""
        response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/golang")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()

        # Check response structure
        self.assertIn("content", data)
        self.assertIn("event_count", data)
        self.assertIn("schema_hash", data)
        self.assertIn("generator_version", data)

        # Check code content
        code = data["content"]
        self.assertIn("package typed", code)
        self.assertIn("FileDownloadedCapture", code)
        self.assertIn("UserSignedUpCapture", code)

        # Check specific generated functions
        self.assertIn("type FileDownloadedOption", code)
        self.assertIn("func FileDownloadedWithFileExtension", code)
        self.assertIn("FileDownloadedCaptureFromBase", code)

        # Verify telemetry was called
        self._test_telemetry_called(mock_report)

    @parameterized.expand(
        [
            ("no_sdk", "", GoSDK.POSTHOG_GO),
            ("posthog_go", "?sdk=posthog-go", GoSDK.POSTHOG_GO),
            ("posthog_go_v2", "?sdk=posthog-go-v2", GoSDK.POSTHOG_GO_V2),
        ]
    )
    def test_golang_endpoint_imports_the_requested_sdk(self, _name, query, sdk):
        response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/golang{query}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data["sdk"], sdk.value)
        imported = [line.strip() for line in data["content"].splitlines() if "github.com/posthog/" in line]
        self.assertEqual(
            imported[-1:],
            [f'"{GO_SDK_IMPORT_PATHS[sdk]}"'],
            "the package imports exactly the requested posthog-go major",
        )

    def test_golang_endpoint_refuses_an_unknown_sdk(self):
        response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/golang?sdk=posthog-go-v3")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "sdk")

    def test_golang_schema_hash_differs_between_sdks(self):
        url = f"/api/projects/{self.project.id}/event_definitions/golang"
        self.assertNotEqual(
            self.client.get(url).json()["schema_hash"],
            self.client.get(f"{url}?sdk=posthog-go-v2").json()["schema_hash"],
        )

    def test_golang_endpoint_excludes_non_core_system_events(self):
        # $money is not a core PostHog event so it should be excluded
        # $pageview is a core event and should be included
        EventDefinition.objects.create(team=self.team, project=self.project, name="$money")
        EventDefinition.objects.create(team=self.team, project=self.project, name="$pageview")

        response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/golang")

        code = response.json()["content"]
        self.assertNotIn("Money", code)
        self.assertIn("Pageview", code)

    @patch("posthog.api.event_definition_generators.base.report_user_action")
    def test_golang_endpoint_handles_no_events(self, mock_report):
        # Delete all events to test this behaviour
        EventDefinition.objects.filter(team=self.team).delete()

        response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/golang")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["event_count"], 0)
        self.assertIn("package typed", data["content"])

        # Verify telemetry was called herre
        self._test_telemetry_called(mock_report)

    @parameterized.expand([(sdk.name.lower(), sdk) for sdk in GoSDK])
    def test_golang_code_compiles(self, _name, sdk):
        """
        This test:
        1. Creates event definitions with schemas
        2. Generates Go code via the API endpoint
        3. Creates a test Go file that uses the generated types
        4. Runs Go compiler to verify no errors

        This ensures the generated code is syntactically correct and type-safe.

        The posthog-go dependency is a local stub resolved through a `replace`
        directive, so the compiler never reaches the network.
        """
        special_event = EventDefinition.objects.create(
            team=self.team, project=self.project, name="user'event\"with\\quotes"
        )
        special_group = SchemaPropertyGroup.objects.create(
            team=self.team, project=self.project, name="Special Properties"
        )
        SchemaPropertyGroupProperty.objects.create(
            property_group=special_group,
            name="prop'with\"quotes",
            property_type="String",
            is_required=True,
        )
        EventSchema.objects.create(event_definition=special_event, property_group=special_group)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)

            response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/golang?sdk={sdk.value}")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            go_content = response.json()["content"]

            # The stub exists only at the requested major's import path, so a package
            # that imports the other major does not resolve.
            module_path = GO_SDK_IMPORT_PATHS[sdk]
            stub_version = "v2.0.0" if module_path.endswith("/v2") else "v0.0.0"
            self._write_posthog_go_stub(tmpdir_path, module_path)

            (tmpdir_path / "go.mod").write_text(
                "module testmodule\n\n"
                "go 1.21\n\n"
                f"require {module_path} {stub_version}\n\n"
                f"replace {module_path} => ./posthog-go\n"
            )

            # Write generated types
            typed_dir = tmpdir_path / "typed"
            typed_dir.mkdir()
            typed_file = typed_dir / "event_definitions.go"
            typed_file.write_text(go_content)

            # Create test file that uses the generated code
            test_file = tmpdir_path / "main.go"
            test_file.write_text(
                """package main

import (
	"time"
	"testmodule/typed"
	"MODULE_PATH"
)

func main() {
	// Test 1: Event with required and optional properties
	cap1 := typed.FileDownloadedCapture(
		"user_123",      // distinct_id (required)
		time.Now(),      // downloaded_at (required)
		"document.pdf",  // file_name (required)
		1024,            // file_size (required)
		typed.FileDownloadedWithFileExtension("pdf"), // optional
		typed.FileDownloadedWithExtraProps(posthog.Properties{
			"custom_field": "custom_value",
		}),
	)
	_ = cap1

	// Test 2: Event with only required properties
	cap2 := typed.UserSignedUpCapture(
		"user_456",
		"user@example.com", // email (required)
		"premium",          // plan (required)
	)
	_ = cap2

	// Test 3: CaptureFromBase extending an existing capture
	base := posthog.Capture{
		DistinctId: "user_789",
		Properties: posthog.Properties{"source": "web"},
	}
	cap3 := typed.FileDownloadedCaptureFromBase(
		base,
		time.Now(),
		"image.png",
		2048,
	)
	_ = cap3

	// Test 4: Event with special characters in name
	cap4 := typed.UserEventWithQuotesCapture(
		"user_999",
		"value", // prop'with"quotes (required)
	)
	_ = cap4
}
""".replace("MODULE_PATH", module_path)
            )

            # Run Go compiler offline; the local stub resolves posthog-go.
            build_result = subprocess.run(
                ["go", "build", "-o", "test", "main.go"],
                cwd=str(tmpdir_path),
                capture_output=True,
                text=True,
                timeout=30,
                env={**os.environ, "GOPROXY": "off", "GOFLAGS": "-mod=mod"},
            )

            # Assert compilation succeeded
            self.assertEqual(
                build_result.returncode,
                0,
                f"Go compilation failed. This indicates the generated code is invalid.\n\n"
                f"STDOUT:\n{build_result.stdout}\n\n"
                f"STDERR:\n{build_result.stderr}\n\n"
                f"Generated Go file:\n{go_content}",
            )

    def test_excludes_unverified_events_without_schema(self):
        EventDefinition.objects.create(team=self.team, project=self.project, name="spam_event")
        EventDefinition.objects.create(team=self.team, project=self.project, name="John Smith clicked button")

        response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/golang")
        code = response.json()["content"]

        self.assertNotIn("spam_event", code)
        self.assertNotIn("John Smith", code)
        # Events with schemas from setUp should still be present
        self.assertIn("FileDownloadedCapture", code)
        self.assertIn("UserSignedUpCapture", code)

    def test_includes_verified_events_without_schema(self):
        definition = EventDefinition.objects.create(team=self.team, project=self.project, name="verified_no_schema")
        set_definition_metadata("event", definition.pk, verified=True)

        response = self.client.get(f"/api/projects/{self.project.id}/event_definitions/golang")
        code = response.json()["content"]

        self.assertIn("VerifiedNoSchemaCapture", code)

    def _write_posthog_go_stub(self, tmpdir_path: Path, module_path: str) -> None:
        """Write a minimal local posthog-go module so the compile check needs no network.

        It provides only the symbols the generated code and main.go reference:
        the Properties map, its Merge method, and the Capture struct.
        """
        stub_dir = tmpdir_path / "posthog-go"
        stub_dir.mkdir()
        (stub_dir / "go.mod").write_text(f"module {module_path}\n\ngo 1.21\n")
        (stub_dir / "posthog.go").write_text(
            """package posthog

type Properties map[string]interface{}

func (p Properties) Merge(other Properties) Properties {
\tresult := Properties{}
\tfor k, v := range p {
\t\tresult[k] = v
\t}
\tfor k, v := range other {
\t\tresult[k] = v
\t}
\treturn result
}

type Capture struct {
\tDistinctId string
\tEvent      string
\tProperties Properties
}
"""
        )

    def _test_telemetry_called(self, mock_report) -> None:
        # Verify telemetry was called
        self.assertEqual(mock_report.call_count, 1)
        call_args = mock_report.call_args
        self.assertEqual(call_args[0][0], self.user)  # user
        self.assertEqual(call_args[0][1], "event definitions generated")
        telemetry_props = call_args[0][2]
        self.assertEqual(telemetry_props["language"], "Go")
        self.assertEqual(telemetry_props["team_id"], self.team.id)
        self.assertEqual(telemetry_props["project_id"], self.project.id)
