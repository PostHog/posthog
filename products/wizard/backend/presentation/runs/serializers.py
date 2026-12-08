from collections.abc import Mapping
from typing import cast

from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema_field
from rest_framework import serializers

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.config import WIZARD_APP_DISCOVERY_MIN_VERSION, WIZARD_APP_PATH_MAX_LENGTH
from products.wizard.backend.facade.contracts import (
    CreateWizardRunInput,
    GitRepositoryWorkspace,
    LocalFolderWorkspace,
    UpdateWizardRunTaskInput,
    WizardWorkspace,
)
from products.wizard.backend.facade.enums import (
    WizardAppPickedBy,
    WizardRunEnvironment,
    WizardRunErrorCode,
    WizardRunStage,
    WizardRunStatus,
    WizardTaskStatus,
    WizardWorkspaceType,
)
from products.wizard.backend.facade.errors import InvalidRepositoryError
from products.wizard.backend.facade.validation import is_wizard_error_code, supports_app_discovery_step
from products.wizard.backend.presentation.registry.serializers import WizardProgramSerializer


class WizardWorkspaceTypeField(serializers.CharField):
    workspace_type: WizardWorkspaceType

    def to_internal_value(self, data: object) -> str:
        value = super().to_internal_value(cast(str, data))
        if value != self.workspace_type.value:
            self.fail("invalid")
        return value


@extend_schema_field({"type": "string", "const": WizardWorkspaceType.LOCAL_FOLDER.value})
class LocalFolderWorkspaceTypeField(WizardWorkspaceTypeField):
    workspace_type = WizardWorkspaceType.LOCAL_FOLDER


@extend_schema_field({"type": "string", "const": WizardWorkspaceType.GIT_REPOSITORY.value})
class GitRepositoryWorkspaceTypeField(WizardWorkspaceTypeField):
    workspace_type = WizardWorkspaceType.GIT_REPOSITORY


_MIN_WIZARD_VERSION = ".".join(str(part) for part in WIZARD_APP_DISCOVERY_MIN_VERSION)


class LocalFolderWorkspaceSerializer(serializers.Serializer):
    type = LocalFolderWorkspaceTypeField(
        help_text="Selects a folder on the user's machine as the workspace.",
    )
    project_name = serializers.CharField(
        allow_blank=False,
        max_length=255,
        help_text="Name of the project in the local folder.",
    )


class GitRepositoryWorkspaceSerializer(serializers.Serializer):
    type = GitRepositoryWorkspaceTypeField(
        help_text="Selects a GitHub repository as the workspace.",
    )
    repository = serializers.CharField(
        allow_blank=False,
        max_length=255,
        help_text="GitHub repository in owner/name format.",
    )

    def validate_repository(self, value: str) -> str:
        repository = value.strip()
        try:
            wizard_facade.validate_git_repository(repository)
        except InvalidRepositoryError:
            raise serializers.ValidationError("Enter a repository in owner/name format.")
        return repository


WizardWorkspaceSchema = PolymorphicProxySerializer(
    component_name="WizardWorkspace",
    serializers={
        WizardWorkspaceType.LOCAL_FOLDER.value: LocalFolderWorkspaceSerializer,
        WizardWorkspaceType.GIT_REPOSITORY.value: GitRepositoryWorkspaceSerializer,
    },
    resource_type_field_name="type",
)


@extend_schema_field(WizardWorkspaceSchema)
class WizardWorkspaceField(serializers.Field):
    def to_internal_value(self, data: object) -> WizardWorkspace:
        if not isinstance(data, Mapping):
            raise serializers.ValidationError("Enter a workspace object.")

        workspace_data = cast(Mapping[str, object], data)
        workspace_type = workspace_data.get("type")
        if workspace_type == WizardWorkspaceType.LOCAL_FOLDER.value:
            local_serializer = LocalFolderWorkspaceSerializer(data=workspace_data)
            local_serializer.is_valid(raise_exception=True)
            return LocalFolderWorkspace(project_name=cast(str, local_serializer.validated_data["project_name"]))
        if workspace_type == WizardWorkspaceType.GIT_REPOSITORY.value:
            repository_serializer = GitRepositoryWorkspaceSerializer(data=workspace_data)
            repository_serializer.is_valid(raise_exception=True)
            return GitRepositoryWorkspace(repository=cast(str, repository_serializer.validated_data["repository"]))
        if "type" not in workspace_data:
            raise serializers.ValidationError({"type": ["This field is required."]})
        raise serializers.ValidationError({"type": ["Select a valid workspace type."]})

    def to_representation(self, value: WizardWorkspace) -> dict[str, object]:
        if isinstance(value, LocalFolderWorkspace):
            return cast(dict[str, object], LocalFolderWorkspaceSerializer(value).data)
        if isinstance(value, GitRepositoryWorkspace):
            return cast(dict[str, object], GitRepositoryWorkspaceSerializer(value).data)
        raise TypeError("Unsupported Wizard workspace")


class WizardRunCreateRequestSerializer(serializers.Serializer):
    program_id = serializers.RegexField(
        regex=r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
        help_text="Registry program to run.",
    )
    environment = serializers.ChoiceField(
        choices=[environment.value for environment in WizardRunEnvironment],
        help_text="Where the setup agent runs.",
    )
    workspace = WizardWorkspaceField(
        help_text="Project that the setup agent works on.",
    )
    idempotency_key = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=255,
        help_text="Unique key that makes cloud run creation safe to retry.",
    )
    wizard_version = serializers.CharField(
        required=False,
        allow_blank=False,
        help_text="Wizard package version to run. Defaults to the backend pin and accepts latest explicitly.",
    )

    def validate_wizard_version(self, value: str) -> str:
        try:
            return wizard_facade.validate_wizard_version(value)
        except ValueError:
            raise serializers.ValidationError("Enter an exact semantic version or latest.")

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        if attrs.get("environment") == WizardRunEnvironment.CLOUD.value and not attrs.get("idempotency_key"):
            raise serializers.ValidationError({"idempotency_key": "This field is required for cloud runs."})
        # Local runs keep any version: wizard releases from 2.87.0 record their own runs with their own version.
        version = attrs.get("wizard_version")
        if (
            attrs.get("environment") == WizardRunEnvironment.CLOUD.value
            and isinstance(version, str)
            and not supports_app_discovery_step(version)
        ):
            raise serializers.ValidationError(
                {"wizard_version": f"Cloud runs need latest or {_MIN_WIZARD_VERSION} or later."}
            )
        return attrs

    def to_contract(self, *, team_id: int, created_by_id: int) -> CreateWizardRunInput:
        return CreateWizardRunInput(
            team_id=team_id,
            created_by_id=created_by_id,
            environment=WizardRunEnvironment(cast(str, self.validated_data["environment"])),
            workspace=cast(WizardWorkspace, self.validated_data["workspace"]),
            program_id=cast(str, self.validated_data["program_id"]),
            wizard_version=cast(str | None, self.validated_data.get("wizard_version")),
            idempotency_key=cast(str | None, self.validated_data.get("idempotency_key")),
        )


class WizardRunStatusUpdateRequestSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=[
            WizardRunStatus.COMPLETED.value,
            WizardRunStatus.FAILED.value,
            WizardRunStatus.CANCELLED.value,
        ],
        help_text="New terminal status for the Wizard run.",
    )
    error_code = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=50,
        help_text="Machine-readable reason the Wizard run failed.",
    )

    def validate_error_code(self, value: str | None) -> str | None:
        if value is None or is_wizard_error_code(value):
            return value
        try:
            WizardRunErrorCode(value)
        except ValueError as error:
            raise serializers.ValidationError("Enter a valid Wizard run error code.") from error
        return value

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        if attrs.get("error_code") is not None and attrs["status"] != WizardRunStatus.FAILED.value:
            raise serializers.ValidationError({"error_code": "Only failed runs can have an error code."})
        return attrs

    def to_status(self) -> WizardRunStatus:
        return WizardRunStatus(cast(str, self.validated_data["status"]))

    def to_error_code(self) -> str | None:
        return cast(str | None, self.validated_data.get("error_code"))


class WizardRunCreatorSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True, help_text="Unique ID of the user who created the Wizard run.")
    first_name = serializers.CharField(read_only=True, help_text="First name of the user who created the Wizard run.")
    last_name = serializers.CharField(read_only=True, help_text="Last name of the user who created the Wizard run.")
    email = serializers.EmailField(read_only=True, help_text="Email address of the user who created the Wizard run.")


class UpdateWizardRunTaskSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=255, help_text="Task name, unique within this run and stable across snapshots."
    )

    status = serializers.ChoiceField(
        choices=WizardTaskStatus.choices,
        help_text="Current task status reported by the setup agent.",
    )


class UpdateWizardRunTaskListSerializer(serializers.Serializer):
    tasks: serializers.ListSerializer[dict[str, object]] = serializers.ListSerializer(
        child=UpdateWizardRunTaskSerializer(),
        max_length=100,
        help_text="Complete task snapshot. An empty list clears the run's tasks.",
    )

    def validate_tasks(self, value: list[dict[str, object]]) -> list[dict[str, object]]:
        names = [task["name"] for task in value]
        if len(set(names)) != len(names):
            raise serializers.ValidationError("Task names must be unique. Use a different name for each task.")
        return value

    def to_contract(self) -> tuple[UpdateWizardRunTaskInput, ...]:
        return tuple(
            UpdateWizardRunTaskInput(
                title=cast(str, task["name"]),
                status=WizardTaskStatus(cast(str, task["status"])),
            )
            for task in self.validated_data["tasks"]
        )


class WizardRunTaskSerializer(serializers.Serializer):
    name = serializers.CharField(source="title", read_only=True, help_text="Task name, unique within this run.")

    status = serializers.ChoiceField(
        read_only=True,
        choices=WizardTaskStatus.choices,
        help_text="Current task status reported by the setup agent.",
    )

    created_at = serializers.DateTimeField(read_only=True, help_text="When the server first received this task.")
    started_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the server first observed this task running."
    )
    completed_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the server first observed this task completed."
    )
    failed_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the server first observed this task failed."
    )

    error_message = serializers.CharField(
        read_only=True, allow_null=True, help_text="Task failure explanation, or null when none is available."
    )


class WizardRunTaskListSerializer(serializers.Serializer):
    tasks = WizardRunTaskSerializer(many=True, read_only=True, help_text="Complete task list in snapshot order.")


class WizardRunAppOptionSerializer(serializers.Serializer):
    path = serializers.CharField(
        read_only=True,
        help_text="Path of the app from the repository root, such as `apps/web`. `.` is that root.",
    )
    framework = serializers.CharField(
        read_only=True, allow_null=True, help_text="Framework the setup agent detected, or null."
    )
    framework_name = serializers.CharField(
        read_only=True, allow_null=True, help_text="Display name of that framework, or null."
    )
    eligible = serializers.BooleanField(read_only=True, help_text="Whether the program can run in this app.")
    pickable = serializers.BooleanField(
        read_only=True,
        help_text="Whether a person can pick this app although the program is not known to run in it.",
    )
    exclusion_reason = serializers.CharField(
        read_only=True, allow_null=True, help_text="Why the app is not eligible, as a code. Null when eligible."
    )
    exclusion_label = serializers.CharField(
        read_only=True, allow_null=True, help_text="Why the app is not eligible, in words. Null when eligible."
    )
    is_main_app = serializers.BooleanField(
        read_only=True, help_text="Whether the setup agent ranked this app as the main app."
    )
    is_run_app = serializers.BooleanField(
        read_only=True, help_text="Whether the run started in this app. For a cloud run it is the repository root."
    )


class WizardRunAppSelectionSerializer(serializers.Serializer):
    program_id = serializers.CharField(read_only=True, help_text="Program the options were worked out for.")
    apps = WizardRunAppOptionSerializer(
        many=True,
        read_only=True,
        help_text="The options: each app the setup agent found, as this program sees it. At most 25.",
    )
    default_app = serializers.CharField(
        read_only=True, allow_null=True, help_text="App the run takes when nobody picks one."
    )
    selected_app = serializers.CharField(
        read_only=True, allow_null=True, help_text="App the run works in. Null until that is settled."
    )
    picked_by = serializers.ChoiceField(
        read_only=True,
        allow_null=True,
        choices=WizardAppPickedBy.choices,
        help_text="Who picked the app: `person` in PostHog, or `default` when nobody picked. A cloud run never records `caller`.",
    )
    expires_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the run stops waiting for a pick. Null when the run is not waiting.",
    )
    nothing_to_set_up_reason = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Why the run has nothing to set up, as a code. Null when the run has an app.",
    )
    nothing_to_set_up_message = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Why the run has nothing to set up, in words. Null when the run has an app.",
    )


class WizardRunAppPickRequestSerializer(serializers.Serializer):
    app_path = serializers.CharField(
        max_length=WIZARD_APP_PATH_MAX_LENGTH,
        help_text="Path of the app to work in, as one of the selection's options gives it.",
    )


class WizardRunSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique ID of the Wizard run.")
    team_id = serializers.IntegerField(read_only=True, help_text="Project that owns the Wizard run.")
    created_by_id = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="User who created the Wizard run, or null if that user no longer exists.",
    )
    created_by = WizardRunCreatorSerializer(
        read_only=True,
        allow_null=True,
        help_text="User who created the Wizard run, or null if that user no longer exists.",
    )
    environment = serializers.ChoiceField(
        read_only=True,
        choices=[environment.value for environment in WizardRunEnvironment],
        help_text="Where the setup agent runs.",
    )
    workspace = WizardWorkspaceField(read_only=True, help_text="Project that the setup agent works on.")
    program = WizardProgramSerializer(read_only=True, help_text="Registry program selected for this run.")
    status = serializers.ChoiceField(
        read_only=True,
        choices=[run_status.value for run_status in WizardRunStatus],
        help_text="Current lifecycle status of the Wizard run.",
    )
    error_code = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Machine-readable failure reason, or null if the run has not failed.",
    )
    error_message = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Safe failure explanation, or null if the run has not failed.",
    )
    stage = serializers.ChoiceField(
        read_only=True,
        allow_null=True,
        choices=[stage.value for stage in WizardRunStage],
        help_text="Current cloud worker stage, or null outside active cloud execution.",
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When the Wizard run was created.")
    updated_at = serializers.DateTimeField(read_only=True, allow_null=True, help_text="When the run last changed.")
    started_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When execution started, or null while queued.",
    )
    finished_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When execution reached a terminal status, or null while active.",
    )
    deadline_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="Cloud execution deadline, or null for local runs.",
    )
    app_selection = WizardRunAppSelectionSerializer(
        read_only=True,
        allow_null=True,
        help_text="The selection: the options the run's creator can pick from, the default, and the app picked. Null when the run asks nothing.",
    )


class WizardRunErrorSerializer(serializers.Serializer):
    type = serializers.CharField(read_only=True, help_text="Error category.")
    code = serializers.CharField(read_only=True, help_text="Machine-readable error code.")
    detail = serializers.CharField(read_only=True, help_text="What happened and how to continue.")
    attr = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Request field associated with the error, when available.",
    )
