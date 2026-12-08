from collections.abc import Sequence
from typing import Any, Literal
from uuid import UUID

from django.db import models

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, Throttled, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.cdp_permissions import CDPPropertyAccessPermission
from posthog.api.documentation import _FallbackSerializer
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.event_usage import report_user_action
from posthog.exceptions import Conflict
from posthog.permissions import REQUIRED_LEVEL_ACTIONS, TeamMemberStrictManagementPermission, get_authenticator_scopes
from posthog.scopes.checks import scopes_not_covered
from posthog.token_bucket import Budget, consume_or_local

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.messaging.backend.facade.provider_imports import (
    CONTACT_STEPS,
    DOMAIN_SETUP_STEP,
    IMPORT_PROVIDER_CHOICES,
    IMPORT_STEP_STATUS_CHOICES,
    PROVIDER_IMPORT_STATUS_CHOICES,
    ImportProviderOption,
    ProviderImportConflict,
    ProviderImportRejected,
    ProviderImportUnavailable,
    check_domain_setup,
    get_provider_import_run,
    list_import_providers,
    list_provider_import_runs,
    start_provider_import,
    template_image_access,
)
from products.messaging.backend.presentation.provider_key_budget import (
    is_sendable_key,
    one_import_start,
    project_key_check,
    spend_person_key_check,
)
from products.workflows.backend.facade.email_images import can_upload_media

CUSTOMERIO_PROVIDER = "customerio"


KEY_SENDING_AUTHENTICATORS = (SessionAuthentication, PersonalAPIKeyAuthentication)


class ImportStepOptionSerializer(serializers.Serializer):
    key = serializers.CharField(
        help_text="Step key to send in `steps` when starting an import, for example `suppressions`."
    )
    label = serializers.CharField(help_text="Display name of the step.")  # type: ignore[assignment]  # field named `label` shadows DRF Field.label
    description = serializers.CharField(help_text="What the step imports and where it lands in PostHog.")
    opt_in = serializers.BooleanField(
        help_text="Whether the step changes more than imported data, such as adding sending domains. Leave it out unless the person asks for it."
    )
    needs = serializers.ListField(
        child=serializers.CharField(),
        help_text="Keys of the steps that must be selected too for this one to run, such as `contacts`. Often empty.",
    )
    counts_as_events = serializers.BooleanField(
        help_text="Whether the step creates or updates people. Each of those counts as one event on the bill."
    )


class ImportSettingChoiceSerializer(serializers.Serializer):
    value = serializers.CharField(help_text="Value to send for this setting when starting an import.")
    label = serializers.CharField(help_text="Display name of the choice.")  # type: ignore[assignment]  # field named `label` shadows DRF Field.label


class ImportSettingOptionSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="Setting key to use in `settings` when starting an import, such as `region`.")
    label = serializers.CharField(help_text="Display name of the setting.")  # type: ignore[assignment]  # field named `label` shadows DRF Field.label
    help = serializers.CharField(help_text="What the setting changes, and how to choose.")
    choices = ImportSettingChoiceSerializer(many=True, help_text="The values the setting accepts.")
    default = serializers.CharField(
        allow_null=True, help_text="The value used when the request leaves this setting out. Null means it's required."
    )


class ImportProviderOptionSerializer(serializers.Serializer):
    key = serializers.ChoiceField(
        choices=IMPORT_PROVIDER_CHOICES, help_text="Provider key to send when starting an import."
    )
    label = serializers.CharField(help_text="Display name of the provider.")  # type: ignore[assignment]  # field named `label` shadows DRF Field.label
    steps = ImportStepOptionSerializer(many=True, help_text="What the provider can import, in the order the steps run.")
    retains_credentials = serializers.BooleanField(
        help_text="Whether PostHog stores the API key for later imports. When false, PostHog deletes the key when the run ends, so each import needs it again."
    )
    api_key_label = serializers.CharField(help_text="Display name of the API key this provider asks for.")
    api_key_help = serializers.CharField(help_text="What kind of key to create, and how PostHog handles it.")
    api_key_url = serializers.URLField(
        allow_null=True, help_text="The page in the provider's app where the person can create the key."
    )
    not_imported = serializers.CharField(
        help_text="What the import can't bring over. Empty when there is nothing to say."
    )
    next_steps = serializers.ListField(
        child=serializers.CharField(), help_text="What the person does once the import has finished, in order."
    )
    settings = ImportSettingOptionSerializer(
        many=True, help_text="Choices to make before starting an import, such as Mailgun's region. Often empty."
    )


class ImportStepCountSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="What the step counted, for example `complained`.")
    label = serializers.CharField(help_text="Display text for the count, including what it means for sends.")  # type: ignore[assignment]  # field named `label` shadows DRF Field.label
    value = serializers.IntegerField(help_text="The count so far.")


class ImportItemStatus(models.TextChoices):
    CREATED = "created", "Created"
    SKIPPED = "skipped", "Left as it is"
    FAILED = "failed", "Failed"
    LISTED = "listed", "Listed"


class ImportStepItemSerializer(serializers.Serializer):
    label = serializers.CharField(help_text="The object's name, for example a template name or a domain.")  # type: ignore[assignment]  # field named `label` shadows DRF Field.label
    status = serializers.ChoiceField(
        choices=ImportItemStatus.choices,
        help_text="`created` when the step made it, `skipped` when it already existed and stayed as it was, `failed` when it could not be made, `listed` when the step only reports it.",
    )
    url = serializers.CharField(allow_null=True, help_text="Where to open the object in PostHog, as an app path.")
    notes = serializers.ListField(
        child=serializers.CharField(), help_text="What to review, or what did not carry over exactly."
    )


class ImportStepProgressSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="Step key, for example `suppressions`.")
    label = serializers.CharField(help_text="Display name of the step.")  # type: ignore[assignment]  # field named `label` shadows DRF Field.label
    status = serializers.ChoiceField(
        choices=IMPORT_STEP_STATUS_CHOICES,
        help_text="`pending` until the step starts, `running` while it imports or waits to retry, then `completed` or `failed`.",
    )
    processed = serializers.IntegerField(help_text="How many records the step read from the provider so far.")
    imported = serializers.IntegerField(
        help_text="How many records the step added or updated in PostHog so far. Records that already existed and need no change may not count."
    )
    warnings = serializers.ListField(
        child=serializers.CharField(), help_text="Problems with single records that did not fail the step."
    )
    last_error = serializers.CharField(
        allow_null=True,
        help_text="The error from the step's most recent failed attempt. A running step retries after an error; a failed step stopped.",
    )
    counts = ImportStepCountSerializer(
        many=True, help_text="A breakdown of what the step did. Only counts above zero appear."
    )
    items = ImportStepItemSerializer(
        many=True,
        help_text="The objects the step handled, with anything to review. Always empty in the list of runs; get the run for them.",
    )
    warnings_omitted = serializers.IntegerField(help_text="How many more warnings there were than `warnings` holds.")
    items_omitted = serializers.IntegerField(
        help_text="How many more objects there were than `items` holds. In the list of runs, this counts every object."
    )
    total = serializers.IntegerField(
        allow_null=True,
        help_text="While the step runs, about how many records it reads in all, when an earlier step of the run read the same records. Null otherwise.",
    )
    seconds_left = serializers.IntegerField(
        allow_null=True,
        help_text="While the step runs, an estimate of the seconds it needs to read the rest of `total`, from its pace so far. Null until the step has a pace and a total.",
    )
    skipped = serializers.BooleanField(
        help_text="True when the step completed without reading anything, because the key can't read it. `warnings` says why."
    )


class ProviderImportRunSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Import run ID.")
    provider = serializers.ChoiceField(choices=IMPORT_PROVIDER_CHOICES, help_text="The provider the run imports from.")
    status = serializers.ChoiceField(
        choices=PROVIDER_IMPORT_STATUS_CHOICES,
        help_text="`queued` until the first step starts, `running`, then `completed` when every step completed or `failed` when any step failed.",
    )
    steps = ImportStepProgressSerializer(many=True, help_text="Progress of each selected step, in run order.")
    created_at = serializers.DateTimeField(help_text="When the run was requested.")
    started_at = serializers.DateTimeField(allow_null=True, help_text="When the first step started.")
    finished_at = serializers.DateTimeField(allow_null=True, help_text="When the last step ended.")
    settings = serializers.DictField(
        child=serializers.CharField(), help_text="The settings the run started with, by setting key."
    )


def _validate_sendable_key(value: str) -> str:
    if not is_sendable_key(value):
        raise serializers.ValidationError("The API key has a line break or another character a key can't contain.")
    return value


class StartProviderImportSerializer(serializers.Serializer):
    provider = serializers.ChoiceField(choices=IMPORT_PROVIDER_CHOICES, help_text="The provider to import from.")
    steps = serializers.ListField(
        child=serializers.CharField(max_length=64),
        min_length=1,
        help_text="Keys of the steps to run, from the `providers` endpoint. They run in the provider's order, whatever order you send.",
    )
    api_key = serializers.CharField(
        required=False,
        write_only=True,
        max_length=512,
        help_text="The provider's API key. For Customer.io, an App API key: leave it out to reuse the stored key. For Resend, a full access key. For Postmark, a server token or the account token. For SendGrid, a key with read access to the selected steps. For Mailgun, an account key that can read suppressions. For Mailchimp, a Marketing API key ending in its data center, such as -us21. For Loops, an API key. PostHog deletes a Resend, Postmark, SendGrid, Mailgun, Mailchimp or Loops key when the run ends, so send it every time. Only someone signed in to PostHog or a personal API key can send a key. OAuth and other delegated tokens, such as an agent or MCP client uses, get a 400 and can only reuse a stored Customer.io key.",
    )
    settings = serializers.DictField(
        child=serializers.CharField(max_length=64),
        required=False,
        help_text="Values for the provider's `settings`, by setting key, from the `providers` endpoint. A setting with a null `default` is required, such as Mailgun's `region`.",
    )

    def validate_api_key(self, value: str) -> str:
        return _validate_sendable_key(value)


class CheckDomainSetupSerializer(serializers.Serializer):
    provider = serializers.ChoiceField(choices=IMPORT_PROVIDER_CHOICES, help_text="The provider to import from.")
    api_key = serializers.CharField(
        write_only=True,
        max_length=512,
        help_text="The provider's API key, the same one you'd start the import with. It isn't stored. Only a request from someone signed in to PostHog can send a key.",
    )
    settings = serializers.DictField(
        child=serializers.CharField(max_length=64),
        required=False,
        help_text="The same `settings` you'd start the import with, such as Mailgun's `region`.",
    )

    def validate_api_key(self, value: str) -> str:
        return _validate_sendable_key(value)


class DomainSetupCheckSerializer(serializers.Serializer):
    fits = serializers.ListField(
        child=serializers.CharField(),
        help_text="Domains the Add sending domains step would add, in the order it adds them.",
    )
    wont_fit = serializers.ListField(
        child=serializers.CharField(),
        help_text="Domains the step would leave out, because the organization reached its limit of domains waiting for verification. Add them once a domain verifies.",
    )
    unverified_slots_left = serializers.IntegerField(
        help_text="How many more domains the organization can add before its domains waiting for verification reach the limit."
    )
    unverified_limit = serializers.IntegerField(
        help_text="How many domains an organization can have waiting for verification at a time."
    )
    checked_all = serializers.BooleanField(
        help_text="False when the check ran out of time before it read every domain from the provider, so the lists may be missing some. The import still checks each one."
    )


class ProviderUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "provider_unavailable"


# The check lists every domain in the person's provider account inside the request, for up to 15 seconds. The import
# window runs one check per key or step change, so a person never needs more than a few a minute.
DOMAIN_CHECK_BUDGET = Budget(burst=10, per_hour=60)
# Each worker's own limit while Redis is down.
DOMAIN_CHECK_FALLBACK_BUDGET = Budget(burst=2, per_hour=60)


class DomainCheckThrottled(Throttled):
    default_detail = "This project checked its sending domains too many times."
    extra_detail_singular = "Try again in {wait} second."
    extra_detail_plural = "Try again in {wait} seconds."


# Rejections the request causes on its own: a step or setting the provider lacks, a missing key, or a run already
# going when the request starts. None of them reach the provider, so they cost the project nothing.
_LOCAL_REJECTIONS = frozenset({"unknown_provider", "invalid_steps", "invalid_settings", "missing_credentials"})


def _credential(request: Request) -> str:
    """A person in the app and their tokens spend separate budgets. Every token shares one, so a new key buys no more."""
    if isinstance(getattr(request, "successful_authenticator", None), SessionAuthentication):
        return "session"
    return "token"


def _provider_not_reached(error: Exception) -> bool:
    if isinstance(error, ProviderImportRejected):
        return error.reason in _LOCAL_REJECTIONS
    return isinstance(error, ProviderImportConflict) and not error.provider_reached


class ProviderImportViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    """
    Background imports from other messaging tools, such as Customer.io, Resend, SendGrid, Mailgun and Mailchimp
    suppressions and unsubscribes.

    A run executes outside the request, so a long provider list does not time out. Poll a run to show its progress.
    """

    scope_object = "hog_flow"
    serializer_class = _FallbackSerializer

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # A run's counts say whether an address was already suppressed or opted out, which the suppression list
        # guards with person:read, so starting a run and reading one need it too.
        if self.action in ("list", "retrieve"):
            return ["hog_flow:read", "person:read"]
        if self.action == "create":
            return ["hog_flow:write", "person:read"]
        return None

    @extend_schema(
        responses={200: ProviderImportRunSerializer(many=True)}, summary="List the most recent provider imports"
    )
    def list(self, request: Request, **kwargs: Any) -> Response:
        self._require_project_access("viewer")
        return Response(ProviderImportRunSerializer(list_provider_import_runs(self.team_id), many=True).data)

    @extend_schema(responses={200: ProviderImportRunSerializer}, summary="Get a provider import and its progress")
    def retrieve(self, request: Request, pk: str | None = None, **kwargs: Any) -> Response:
        self._require_project_access("viewer")
        try:
            run = get_provider_import_run(self.team_id, UUID(str(pk)))
        except ValueError:
            run = None
        if run is None:
            raise NotFound("Import not found.")
        return Response(ProviderImportRunSerializer(run).data)

    @validated_request(
        request_serializer=StartProviderImportSerializer,
        responses={
            201: OpenApiResponse(response=ProviderImportRunSerializer),
            400: OpenApiResponse(
                description="The provider or a step is unknown, or the API key is missing or rejected."
            ),
            409: OpenApiResponse(description="An import from this provider is running, or a different key is stored."),
            429: OpenApiResponse(description="Too many imports started or domains checked. Wait, then try again."),
            503: OpenApiResponse(description="The provider did not respond while checking the API key."),
        },
        summary="Start a background import from another messaging tool",
    )
    def create(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        self._require_project_access("editor")

        data = request.validated_data
        if {"automations", "transactional"} & set(data["steps"]):
            # Both create workflows, so they need the property access that editing a workflow needs.
            permission = CDPPropertyAccessPermission()
            if not permission.has_permission(request, self):
                raise PermissionDenied(permission.message)
        # The import runs in the background without this request, so the key's scopes are checked here.
        scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
        if (
            "automations" in data["steps"]
            and scopes is not None
            and "*" not in scopes
            and scopes_not_covered(scopes, ["cohort:write"])
        ):
            raise PermissionDenied(
                "Importing automations can create cohorts, so this key needs the cohort:write scope. "
                "Leave out Automations, or use a key that has it."
            )
        if CONTACT_STEPS & set(data["steps"]):
            # Contacts create people and fill cohorts, like the people upload, so they need the same rights.
            if (
                scopes is not None
                and "*" not in scopes
                and scopes_not_covered(scopes, ["cohort:write", "person:write"])
            ):
                raise PermissionDenied(
                    "Importing contacts writes people and cohorts, so this key needs the person:write and "
                    "cohort:write scopes. Leave out Contacts, or use a key that has them."
                )
            if not authorization.check(
                resource=Resource(type=ResourceType.PERSON, project_id=self.team_id), action=Action.EDIT
            ):
                raise PermissionDenied("You need edit access to persons to import contacts.")
            # The Customer.io key stays stored for the project, so anyone else could read every profile with it.
            if data["provider"] == CUSTOMERIO_PROVIDER:
                if not authorization.check(resource=Resource.project(self.team.id), action=Action.EDIT):
                    raise PermissionDenied("Only project admins can import Customer.io contacts.")
        if DOMAIN_SETUP_STEP in data["steps"]:
            # Adding a domain by hand needs these too, so the import can't add one for someone who couldn't.
            if scopes is not None and "*" not in scopes and scopes_not_covered(scopes, ["integration:write"]):
                raise PermissionDenied(
                    "Adding sending domains creates email senders, so this key needs the integration:write scope. "
                    "Leave out Add sending domains, or use a key that has it."
                )
            if not TeamMemberStrictManagementPermission().has_permission(request, self):
                raise PermissionDenied(
                    "You need permission to add integrations in this project to add sending domains."
                )
            if not authorization.check(
                resource=Resource(type=ResourceType.INTEGRATION, project_id=self.team.id), action=Action.EDIT
            ):
                raise PermissionDenied("You need edit access to integrations to add sending domains.")
        # After the access checks, so a token that lacks a scope hears about the scope, and before any charge.
        self._refuse_key_from_a_token(request, data.get("api_key"))
        if data["provider"] == CUSTOMERIO_PROVIDER and data.get("api_key"):
            # A new Customer.io key is saved as the project's integration, so it needs the rights adding one takes.
            if scopes is not None and "*" not in scopes and scopes_not_covered(scopes, ["integration:write"]):
                raise PermissionDenied(
                    "Saving a Customer.io key adds it to the project's integrations, so this key needs the "
                    "integration:write scope."
                )
            if not authorization.check(
                resource=Resource(type=ResourceType.INTEGRATION, project_id=self.team.id), action=Action.EDIT
            ):
                raise PermissionDenied("You need edit access to integrations to save a Customer.io key.")
            if not TeamMemberStrictManagementPermission().has_permission(request, self):
                raise PermissionDenied("Only project admins can save a Customer.io key.")
        spend_person_key_check(request.user.id, self.team_id, _credential(request), "start")
        provider = next((provider for provider in self._providers() if provider.key == data["provider"]), None)
        if provider is None:
            raise ValidationError(f"Unknown import provider: {data['provider']}.")
        if unknown := sorted(set(data["steps"]) - {step.key for step in provider.steps}):
            raise ValidationError(f"{provider.label} has no step named {', '.join(unknown)}.")
        try:
            with (
                one_import_start(self.team_id, data["provider"]),
                project_key_check(
                    self.team_id,
                    "domain_setup_start" if DOMAIN_SETUP_STEP in data["steps"] else "start",
                    provider_not_reached=_provider_not_reached,
                ),
            ):
                run = start_provider_import(
                    self.team_id,
                    data["provider"],
                    data["steps"],
                    data.get("api_key"),
                    request.user.id,
                    data.get("settings"),
                    template_image_access(
                        can_upload=lambda: can_upload_media(
                            team_id=self.team_id, user_id=request.user.id, scopes=scopes
                        ),
                    ),
                )
        except ProviderImportRejected as e:
            report_user_action(
                request.user,
                "workflows import run",
                {"source": data["provider"], "stage": "rejected", "reason": e.reason, "dry_run": False},
                team=self.team,
                request=request,
            )
            raise ValidationError(str(e)) from e
        except ProviderImportConflict as e:
            raise Conflict(str(e)) from e
        except ProviderImportUnavailable as e:
            raise ProviderUnavailable(str(e)) from e

        report_user_action(
            request.user,
            "workflows import run",
            {"source": run.provider, "stage": "started", "steps": [step.key for step in run.steps], "dry_run": False},
            team=self.team,
            request=request,
        )
        return Response(ProviderImportRunSerializer(run).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        responses={200: ImportProviderOptionSerializer(many=True)},
        summary="List the providers and what each can import",
    )
    @action(detail=False, methods=["get"], required_scopes=["hog_flow:read"])
    def providers(self, request: Request, **kwargs: Any) -> Response:
        return Response(ImportProviderOptionSerializer(self._providers(), many=True).data)

    @validated_request(
        request_serializer=CheckDomainSetupSerializer,
        responses={
            200: OpenApiResponse(response=DomainSetupCheckSerializer),
            400: OpenApiResponse(
                description="The provider can't add sending domains, or the API key is missing or rejected."
            ),
            429: OpenApiResponse(description="Too many imports started or domains checked. Wait, then try again."),
            503: OpenApiResponse(description="The provider did not respond."),
        },
        summary="Check which sending domains an import would add",
    )
    @action(detail=False, methods=["post"], url_path="domain_setup_check", required_scopes=["hog_flow:read"])
    def domain_setup_check(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        data = request.validated_data
        self._refuse_key_from_a_token(request, data["api_key"])
        self._require_project_access("editor")
        spend_person_key_check(request.user.id, self.team_id, _credential(request), "domain_check")
        provider = next((option for option in self._providers() if option.key == data["provider"]), None)
        if provider is None:
            raise ValidationError(f"Unknown import provider: {data['provider']}.")
        if DOMAIN_SETUP_STEP not in {step.key for step in provider.steps}:
            raise ValidationError(f"{provider.label} can't add sending domains.")
        # After the access check, the default throttles and the step check, so a request they refuse spends none of the
        # budget.
        decision = consume_or_local(
            f"email_import_domain_check_rate:{self.team_id}", DOMAIN_CHECK_BUDGET, fallback=DOMAIN_CHECK_FALLBACK_BUDGET
        )
        if not decision.allowed:
            raise DomainCheckThrottled(decision.retry_after)
        try:
            with project_key_check(self.team_id, "domain_check", provider_not_reached=_provider_not_reached):
                check = check_domain_setup(
                    self.team_id,
                    str(self.team.organization_id),
                    data["provider"],
                    data["api_key"],
                    data.get("settings") or {},
                )
        except ProviderImportRejected as e:
            raise ValidationError(str(e)) from e
        except ProviderImportUnavailable as e:
            raise ProviderUnavailable(str(e)) from e
        return Response(DomainSetupCheckSerializer(check).data)

    def _refuse_key_from_a_token(self, request: Request, api_key: str | None) -> None:
        # Agents and MCP clients connect with OAuth and other delegated tokens, and a key sent through one can stay in
        # the client's history. Only a person in the import window or a personal API key the customer scripts with
        # can send one. The type must match exactly: a delegated token's authenticator subclasses the personal API key one.
        if api_key and type(getattr(request, "successful_authenticator", None)) not in KEY_SENDING_AUTHENTICATORS:
            raise ValidationError(
                "A provider API key can only be entered in PostHog. Start the import under Workflows, Opt-outs, "
                "Import from another tool, and paste the key there."
            )

    def _providers(self) -> Sequence[ImportProviderOption]:
        return list_import_providers()

    def _require_project_access(self, level: Literal["viewer", "editor"]) -> None:
        # Runs cover the whole project, not one workflow. Without this check, access to a single workflow would be
        # enough to read or start every import.
        if not authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id),
            action=REQUIRED_LEVEL_ACTIONS[level],
        ):
            raise PermissionDenied(f"You need project-wide workflow {level} access to use messaging imports.")
