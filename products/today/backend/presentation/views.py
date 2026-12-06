"""DRF views for today. They read the request, call the facade and serialize the result."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

from django.http import HttpResponse

import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from pydantic import TypeAdapter
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle, UserRateThrottle

from posthog.api.mixins import validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.llm.system_one import SystemOneNotConfigured, SystemOneRequestFailed
from posthog.models import User
from posthog.permissions import get_authenticator_scopes, get_authenticator_user_credential
from posthog.rate_limit import BurstRateThrottle, SustainedRateThrottle
from posthog.utils import UUID_REGEX

from products.signals.backend.facade import api as signals
from products.signals.backend.facade.scout_access import has_canonical_team_access

from ..facade import api, contracts
from ..facade.enums import PlaceIcon, PlaceItemKind, RailDisplay
from .serializers import (
    AddPlaceItemsSerializer,
    CreatePlaceSerializer,
    ExcerptChoiceRequestSerializer,
    ExcerptChoiceSerializer,
    FigureMarksSerializer,
    HiddenPulseNumbersSerializer,
    HighlightsQuerySerializer,
    HighlightsSerializer,
    KeyClausesQuerySerializer,
    MovePlaceItemSerializer,
    PlaceIconsSerializer,
    PlaceSerializer,
    PlacesSerializer,
    PulsePinsSerializer,
    RailDisplaySerializer,
    ReplacePlacesSerializer,
    ReportKeyClausesSerializer,
    ReportPageSerializer,
    SeasonalChecklistSerializer,
    SeasonalProgressSerializer,
    SetHiddenPulseNumbersSerializer,
    SetPlaceIconSerializer,
    UpdatePlaceItemSerializer,
    UpdatePlaceSerializer,
    WrappedAudioQuerySerializer,
    WrappedSerializer,
)

logger = structlog.get_logger(__name__)
JEV_UNAVAILABLE = OpenApiResponse(description="The decision model is unavailable.")


class JevUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "The decision model is unavailable."
    default_code = "jev_unavailable"


class JevBurstThrottle(UserRateThrottle):
    scope = "today_jev_burst"
    rate = "60/minute"


class JevSustainedThrottle(UserRateThrottle):
    scope = "today_jev_sustained"
    rate = "1500/day"


JEV_THROTTLES = [BurstRateThrottle, SustainedRateThrottle, JevBurstThrottle, JevSustainedThrottle]


class PulsePinsBurstThrottle(UserRateThrottle):
    scope = "today_pulse_pins_burst"
    rate = "30/minute"


class PulsePinsSustainedThrottle(UserRateThrottle):
    scope = "today_pulse_pins_sustained"
    rate = "300/day"


PULSE_PIN_THROTTLES = [BurstRateThrottle, SustainedRateThrottle, PulsePinsBurstThrottle, PulsePinsSustainedThrottle]


class PlacesBurstThrottle(UserRateThrottle):
    scope = "today_places_burst"
    rate = "120/minute"


class PlacesSustainedThrottle(UserRateThrottle):
    scope = "today_places_sustained"
    rate = "3000/day"


class WrappedGenerateThrottle(UserRateThrottle):
    scope = "today_wrapped_generate"
    rate = "10/hour"


WRAPPED_NOT_FOUND = OpenApiResponse(description="The person is not offered a Wrapped.")
# A ready Wrapped is never made again, so its recordings never change.
WRAPPED_AUDIO_CACHE = "private, max-age=604800, immutable"

PLACES_WRITE_ACTIONS = (
    "replace_places",
    "create_place",
    "place",
    "add_place_items",
    "place_item",
    "move_place_item",
    "set_place_icon",
    "set_places_display",
    "reset_places",
)
PLACE_ID = r"(?P<place_id>(?!(?:display|reset|create|icons)(?:/|$))[A-Za-z0-9_-]{1,64})"
ITEM_ID = r"(?P<item_id>[A-Za-z0-9_-]{1,64})"
_PLACES_LIST = TypeAdapter(list[contracts.Place])
_LINK_TARGET = TypeAdapter(contracts.PlaceLinkTarget)
PLACES_NOT_FOUND = OpenApiResponse(description="No such place or item, or the person does not have the new navigation.")
PLACES_NOT_STARTED = (
    "This person has no saved places yet. They appear once the person opens PostHog with the new navigation."
)


@contextmanager
def _place_errors() -> Iterator[None]:
    try:
        yield
    except contracts.PlacesNotStarted as error:
        raise ValidationError(PLACES_NOT_STARTED) from error
    except contracts.PlacesInvalid as error:
        raise ValidationError(str(error)) from error
    except contracts.PlaceNotFound as error:
        raise NotFound(str(error)) from error


@contextmanager
def _jev_errors_as_responses(team_id: int) -> Iterator[None]:
    try:
        yield
    except SystemOneRequestFailed as error:
        logger.warning("today_jev_unavailable", team_id=team_id, reason=type(error).__name__, status=error.status_code)
        raise JevUnavailable() from error
    except (SystemOneNotConfigured, contracts.JevTimedOut) as error:
        logger.warning("today_jev_unavailable", team_id=team_id, reason=type(error).__name__)
        raise JevUnavailable() from error


class TodayViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    scope_object = "today"
    scope_object_read_actions = [
        "excerpt_choice",
        "highlights",
        "pulse_pins",
        "seasonal_checklist",
        "places",
        "place_icons",
        "wrapped",
        "wrapped_audio",
    ]
    scope_object_write_actions = [
        "set_pulse_pins",
        "set_hidden_pulse_numbers",
        "set_seasonal_progress",
        "reset_seasonal_progress",
        "generate_wrapped",
        *PLACES_WRITE_ACTIONS,
    ]

    def get_throttles(self) -> list[BaseThrottle]:
        if self.action in (
            "set_pulse_pins",
            "set_hidden_pulse_numbers",
            "set_seasonal_progress",
            "reset_seasonal_progress",
        ):
            return [throttle() for throttle in PULSE_PIN_THROTTLES]
        if self.action in PLACES_WRITE_ACTIONS:
            return [
                throttle()
                for throttle in (BurstRateThrottle, SustainedRateThrottle, PlacesBurstThrottle, PlacesSustainedThrottle)
            ]
        if self.action == "generate_wrapped":
            return [BurstRateThrottle(), SustainedRateThrottle(), WrappedGenerateThrottle()]
        return super().get_throttles()

    def _places_user(self) -> User:
        user = cast(User, self.request.user)
        if not api.is_places_enabled_for(user, self.team):
            raise NotFound()
        if not self._project_owner_access(self.request):
            raise PermissionDenied()
        return user

    def _jev_user(self) -> User:
        user = cast(User, self.request.user)
        if not api.may_ask_jev(user, self.team):
            raise NotFound()
        return user

    def _project_owner_access(self, request: Request) -> bool:
        credential = get_authenticator_user_credential(request.successful_authenticator)
        return has_canonical_team_access(
            self.team, self.user_permissions, credential.scoped_teams if credential is not None else None
        )

    def _check_report_access(self, user: User) -> None:
        if not signals.may_read_reports(user=user, team=self.team):
            raise PermissionDenied()

    @validated_request(
        query_serializer=HighlightsQuerySerializer,
        responses={200: OpenApiResponse(response=HighlightsSerializer)},
        summary="Get today's highlights",
        description="The project's key metrics and up to 6 ranked items, each labeled risk or opportunity. Queries, rules and copy templates make every item; no AI is used. The highlights are computed in the background and stay fresh for 15 minutes per person, or 1 minute when a source failed. The call never waits: while they are computed, it returns `computing` with the last ready highlights of the day, so poll every 2 seconds until the status is `ready` or `failed`. 404 when the person does not have the new navigation. A scoped key needs query:read as well, because every highlight runs a query.",
    )
    @action(detail=False, methods=["get"], url_path="highlights", required_scopes=["today:read", "query:read"])
    def highlights(self, request: Request, **kwargs) -> Response:
        user = cast(User, request.user)
        if not api.is_enabled_for(user, self.team):
            raise NotFound()
        scopes = get_authenticator_scopes(request.successful_authenticator)
        found = api.get_highlights(
            team=self.team,
            user=user,
            scopes=None if scopes is None else frozenset(scopes),
            refresh=request.validated_query_data["refresh"],
        )
        return Response(HighlightsSerializer(found).data)

    @validated_request(
        responses={
            200: OpenApiResponse(response=SeasonalChecklistSerializer),
            404: OpenApiResponse(description="No checklist for this person."),
        },
        summary="Get the seasonal checklist",
        description="The active seasonal checklist and its items, in order, with whether each item is already done for this person. 404 when the person does not have the new navigation or the seasonal checklist flag, or when no campaign is active.",
    )
    @action(detail=False, methods=["get"], url_path="seasonal_checklist")
    def seasonal_checklist(self, request: Request, **kwargs) -> Response:
        scopes = get_authenticator_scopes(request.successful_authenticator)
        found = api.get_seasonal_checklist(
            team=self.team,
            user=cast(User, request.user),
            scopes=None if scopes is None else frozenset(scopes),
            project_owner_access=self._project_owner_access(request),
        )
        if found is None:
            raise NotFound()
        return Response(SeasonalChecklistSerializer(found).data)

    @validated_request(
        request_serializer=SeasonalProgressSerializer,
        responses={
            200: OpenApiResponse(response=SeasonalProgressSerializer),
            404: OpenApiResponse(description="No checklist for this person, or the campaign is not the active one."),
        },
        summary="Save the person's seasonal checklist progress",
        description="Replaces the items the person ticked in the active campaign and whether they hid the checklist. Saved per person and project, so it follows them to every device. Item keys the campaign does not have are dropped. 403 when the caller cannot reach the project that owns this environment. 404 when the person does not have the new navigation or the seasonal checklist flag, or when the campaign is not the active one.",
    )
    @action(detail=False, methods=["put"], url_path="seasonal_checklist/progress")
    def set_seasonal_progress(self, request: Request, **kwargs) -> Response:
        if not self._project_owner_access(request):
            raise PermissionDenied()
        data = request.validated_data
        saved = api.set_seasonal_progress(
            team=self.team,
            user=cast(User, request.user),
            campaign=data.campaign,
            completed_keys=data.completed_keys,
            dismissed=data.dismissed,
        )
        if saved is None:
            raise NotFound()
        return Response(SeasonalProgressSerializer(saved).data)

    @validated_request(
        responses={
            204: OpenApiResponse(description="Progress forgotten."),
            404: OpenApiResponse(description="No checklist for this person."),
        },
        summary="Reset the person's seasonal checklist progress",
        description="Forgets the items the person ticked and whether they hid the checklist, for the active campaign. Items PostHog sees as done stay done. 403 when the caller cannot reach the project that owns this environment. 404 when the person does not have the new navigation or the seasonal checklist flag, or when no campaign is active.",
    )
    @set_seasonal_progress.mapping.delete
    def reset_seasonal_progress(self, request: Request, **kwargs) -> Response:
        if not self._project_owner_access(request):
            raise PermissionDenied()
        if not api.reset_seasonal_progress(team=self.team, user=cast(User, request.user)):
            raise NotFound()
        return Response(status=204)

    @validated_request(
        responses={200: OpenApiResponse(response=WrappedSerializer), 404: WRAPPED_NOT_FOUND},
        summary="Get the project's Wrapped",
        description="The project's Wrapped for the year: an animated walk through the products the project used, with one number for each. The Wrapped is made once per project, in the background, after someone starts it. While the status is `computing`, poll every 3 seconds. 404 when the person does not have the new navigation or the Wrapped flag.",
    )
    @action(detail=False, methods=["get"], url_path="wrapped")
    def wrapped(self, request: Request, **kwargs) -> Response:
        found = api.get_wrapped(team=self.team, user=cast(User, request.user))
        if found is None:
            raise NotFound()
        return Response(WrappedSerializer(found).data)

    @validated_request(
        responses={200: OpenApiResponse(response=WrappedSerializer), 404: WRAPPED_NOT_FOUND},
        summary="Start the project's Wrapped",
        description="Starts making the project's Wrapped and returns its state. Does nothing when a Wrapped is computing or ready, so it is safe to call again. A failed Wrapped starts again. Numbers come from queries over the year's data. AI only rewords the narration, and only when the organization allows AI data processing. 404 when the person does not have the new navigation or the Wrapped flag.",
    )
    @action(detail=False, methods=["post"], url_path="wrapped/generate", required_scopes=["today:write", "query:read"])
    def generate_wrapped(self, request: Request, **kwargs) -> Response:
        found = api.generate_wrapped(team=self.team, user=cast(User, request.user))
        if found is None:
            raise NotFound()
        return Response(WrappedSerializer(found).data)

    # Not `validated_request`: it checks that the view returns a DRF Response, and a DRF Response would render
    # the MP3 bytes as JSON.
    @extend_schema(
        parameters=[WrappedAudioQuerySerializer],
        responses={
            (200, "audio/mpeg"): OpenApiResponse(
                response=OpenApiTypes.BINARY, description="The recording, as an MP3 file."
            ),
            404: OpenApiResponse(description="No recording for that line, or the person is not offered a Wrapped."),
        },
        summary="Get the recording of a Wrapped narration line",
        description="The voice recording of one narration line of the ready Wrapped, as `audio/mpeg`. Only lines with an `audio` key in the script have one. The response does not support range requests, so load the whole file before you play it.",
    )
    @action(detail=False, methods=["get"], url_path="wrapped/audio")
    def wrapped_audio(self, request: Request, **kwargs) -> HttpResponse:
        query = WrappedAudioQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        audio = api.wrapped_audio(team=self.team, user=cast(User, request.user), line=query.validated_data["line"])
        if audio is None:
            raise NotFound()
        return HttpResponse(audio, content_type="audio/mpeg", headers={"Cache-Control": WRAPPED_AUDIO_CACHE})

    @validated_request(
        responses={200: OpenApiResponse(response=PulsePinsSerializer)},
        summary="Get the numbers the person keeps",
        description="The numbers the person keeps at the start of the key numbers on their home, in order. Suggestions fill the free places. 404 when the person does not have the new navigation.",
    )
    @action(detail=False, methods=["get"], url_path="pulse_pins")
    def pulse_pins(self, request: Request, **kwargs) -> Response:
        user = cast(User, request.user)
        if not api.is_enabled_for(user, self.team):
            raise NotFound()
        scopes = get_authenticator_scopes(request.successful_authenticator)
        found = api.get_pulse_pins(team=self.team, user=user, scopes=None if scopes is None else frozenset(scopes))
        return Response(PulsePinsSerializer(found).data)

    @validated_request(
        request_serializer=PulsePinsSerializer,
        responses={200: OpenApiResponse(response=PulsePinsSerializer)},
        summary="Set the numbers the person keeps",
        description="Replaces the numbers the person keeps at the start of the key numbers, in order. Repeated keys are dropped and only the first 4 are kept. The next highlights request computes the new numbers. 404 when the person does not have the new navigation.",
    )
    @pulse_pins.mapping.put
    def set_pulse_pins(self, request: Request, **kwargs) -> Response:
        user = cast(User, request.user)
        if not api.is_enabled_for(user, self.team):
            raise NotFound()
        scopes = get_authenticator_scopes(request.successful_authenticator)
        saved = api.set_pulse_pins(
            team=self.team,
            user=user,
            pins=request.validated_data.pins,
            scopes=None if scopes is None else frozenset(scopes),
        )
        return Response(PulsePinsSerializer(saved).data)

    @validated_request(
        request_serializer=SetHiddenPulseNumbersSerializer,
        responses={200: OpenApiResponse(response=HiddenPulseNumbersSerializer)},
        summary="Set the numbers the person hid",
        description="Replaces the numbers the person hid from the key numbers. Suggestions skip them, so the next highlights request computes other numbers in their places. Repeated keys are dropped and only the last 50 are kept. 404 when the person does not have the new navigation.",
    )
    @action(detail=False, methods=["put"], url_path="pulse_pins/hidden")
    def set_hidden_pulse_numbers(self, request: Request, **kwargs) -> Response:
        user = cast(User, request.user)
        if not api.is_enabled_for(user, self.team):
            raise NotFound()
        scopes = get_authenticator_scopes(request.successful_authenticator)
        saved = api.set_hidden_pulse_numbers(
            team=self.team,
            user=user,
            keys=request.validated_data["keys"],
            scopes=None if scopes is None else frozenset(scopes),
        )
        return Response(HiddenPulseNumbersSerializer(saved).data)

    @validated_request(
        responses={200: OpenApiResponse(response=ReportPageSerializer)},
        summary="Get a report's page",
        description="What the Today report page shows for a report: its lead, the proposal and the impact sentence cut to whole sentences, and the pull request it names. Sample report ids return the built-in sample reports. 404 when the report is missing or the person does not have the new navigation. 403 when the person may not read Inbox reports, and a scoped key needs task:read as well, because the page shows the report's signals.",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=rf"reports/(?P<report_id>{UUID_REGEX}|sample-[a-z]+)/page",
        required_scopes=["today:read", "inbox:read"],
    )
    def report_page(self, request: Request, report_id: str, **kwargs) -> Response:
        user = cast(User, request.user)
        if not api.is_enabled_for(user, self.team):
            raise NotFound()
        self._check_report_access(user)
        page = api.report_page(team=self.team, report_id=report_id)
        if page is None:
            raise NotFound()
        return Response(ReportPageSerializer(page).data)

    @validated_request(
        query_serializer=KeyClausesQuerySerializer,
        responses={
            200: OpenApiResponse(response=ReportKeyClausesSerializer),
            503: JEV_UNAVAILABLE,
        },
        summary="Mark the key clauses of a report",
        description="The clauses in the report page's lead, impact sentence and proposal that state the problem, its cause or the fix, each with sentences from the report that explain it. Only clauses the report explains further are returned, at most 2 across all texts. 404 when the report is missing or the person may not use Jev.",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=rf"reports/(?P<report_id>{UUID_REGEX})/key_clauses",
        required_scopes=["today:read", "inbox:read"],
        throttle_classes=JEV_THROTTLES,
    )
    def key_clauses(self, request: Request, report_id: str, **kwargs) -> Response:
        user = self._jev_user()
        self._check_report_access(user)
        include_impact = request.validated_query_data["include_impact"]
        with _jev_errors_as_responses(self.team.id):
            found = api.report_key_clauses(
                team=self.team, user=user, report_id=report_id, include_impact=include_impact
            )
        if found is None:
            raise NotFound()
        return Response(ReportKeyClausesSerializer(found).data)

    @validated_request(
        responses={200: OpenApiResponse(response=FigureMarksSerializer), 503: JEV_UNAVAILABLE},
        summary="Mark the numbers of a report with their sources",
        description="The numbers in the report's lead and impact sentence that a signal or the agent's research states, each with the sentence that states it. A number is marked only when the decision model is sure it is a measured result and that one source states the same result. 404 when the report is missing or the person may not use Jev.",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=rf"reports/(?P<report_id>{UUID_REGEX})/figure_marks",
        required_scopes=["today:read", "inbox:read"],
        throttle_classes=JEV_THROTTLES,
    )
    def figure_marks(self, request: Request, report_id: str, **kwargs) -> Response:
        user = self._jev_user()
        self._check_report_access(user)
        with _jev_errors_as_responses(self.team.id):
            marks = api.report_figure_marks(team=self.team, user=user, report_id=report_id)
        if marks is None:
            raise NotFound()
        return Response(FigureMarksSerializer({"marks": marks}).data)

    @validated_request(
        request_serializer=ExcerptChoiceRequestSerializer,
        responses={
            200: OpenApiResponse(response=ExcerptChoiceSerializer),
            503: JEV_UNAVAILABLE,
        },
        summary="Pick the code excerpt a finding describes",
        description="Asks the decision model which of several code excerpts shows what a finding describes. Returns null when it is unsure. 404 when the person may not use Jev.",
    )
    @action(detail=False, methods=["post"], url_path="excerpt_choice", throttle_classes=JEV_THROTTLES)
    def excerpt_choice(self, request: Request, **kwargs) -> Response:
        user = self._jev_user()
        with _jev_errors_as_responses(self.team.id):
            index = api.pick_code_excerpt(
                team=self.team,
                user=user,
                finding=request.validated_data["finding"],
                excerpts=request.validated_data["excerpts"],
            )
        return Response(ExcerptChoiceSerializer({"index": index}).data)

    @validated_request(
        responses={200: OpenApiResponse(response=PlacesSerializer), 404: PLACES_NOT_FOUND},
        summary="List the places on the rail",
        description="The person's own navigation rail in this project, top to bottom. Each place is a tile that opens a sidebar of links and section headings, or a link tile that opens one page. Use the ids from here to change places and items. places is null until the person opens the new navigation once. 404 when the person does not have the new navigation.",
    )
    @action(detail=False, methods=["get"], url_path="places")
    def places(self, request: Request, **kwargs) -> Response:
        user = self._places_user()
        return Response(PlacesSerializer(api.get_places(team=self.team, user_id=user.id)).data)

    @validated_request(
        request_serializer=ReplacePlacesSerializer,
        responses={
            200: OpenApiResponse(response=PlacesSerializer),
            409: OpenApiResponse(
                response=PlacesSerializer, description="Another change came first. The body holds the current places."
            ),
            404: PLACES_NOT_FOUND,
        },
        summary="Replace the whole rail",
        description="Saves the whole rail at once, as the app does after each edit. base_version must be the version the change starts from.",
    )
    @places.mapping.put
    def replace_places(self, request: Request, **kwargs) -> Response:
        user = self._places_user()
        data = request.validated_data
        try:
            with _place_errors():
                saved = api.replace_places(
                    team=self.team,
                    user_id=user.id,
                    places=None if data["places"] is None else _PLACES_LIST.validate_python(data["places"]),
                    rail_display=RailDisplay(data["rail_display"]),
                    base_version=data["base_version"],
                )
        except contracts.PlacesConflict as conflict:
            return Response(PlacesSerializer(conflict.current).data, status=status.HTTP_409_CONFLICT)
        return Response(PlacesSerializer(saved).data)

    @validated_request(
        request_serializer=CreatePlaceSerializer,
        responses={
            201: OpenApiResponse(response=PlaceSerializer),
            400: OpenApiResponse(description="Invalid input."),
            404: PLACES_NOT_FOUND,
        },
        summary="Create a place on the rail",
        description="Adds a tile to the rail. Give items to fill its sidebar with links and section headings in one call. Give link instead to make a link tile, which opens one page with no sidebar.",
    )
    @action(detail=False, methods=["post"], url_path="places/create")
    def create_place(self, request: Request, **kwargs) -> Response:
        user = self._places_user()
        data = request.validated_data
        link = data.get("link")
        with _place_errors():
            place = api.create_place(
                team=self.team,
                user_id=user.id,
                name=data["name"],
                icon=data.get("icon") or ("" if link else PlaceIcon.STAR.value),
                items=[_draft(item) for item in data.get("items", [])],
                link=_LINK_TARGET.validate_python(link) if link else None,
                position=data.get("position"),
                show_pinned=data["show_pinned"],
                show_recents=data["show_recents"],
                all_products=data["all_products"],
            )
        return Response(PlaceSerializer(place).data, status=status.HTTP_201_CREATED)

    @validated_request(
        request_serializer=UpdatePlaceSerializer,
        responses={
            200: OpenApiResponse(response=PlaceSerializer),
            204: OpenApiResponse(description="Removed."),
            404: PLACES_NOT_FOUND,
        },
        summary="Change or remove a place",
        description="PATCH renames a place, changes its icon or automatic sections, or moves it on the rail. DELETE removes it from the rail.",
    )
    @action(detail=False, methods=["patch", "delete"], url_path=f"places/{PLACE_ID}")
    def place(self, request: Request, place_id: str, **kwargs) -> Response:
        user = self._places_user()
        with _place_errors():
            if request.method == "DELETE":
                api.delete_place(team=self.team, user_id=user.id, place_id=place_id)
                return Response(status=status.HTTP_204_NO_CONTENT)
            data = dict(request.validated_data)
            position = data.pop("position", None)
            place = api.update_place(
                team=self.team, user_id=user.id, place_id=place_id, changes=data, position=position
            )
        return Response(PlaceSerializer(place).data)

    @validated_request(
        request_serializer=AddPlaceItemsSerializer,
        responses={200: OpenApiResponse(response=PlaceSerializer), 404: PLACES_NOT_FOUND},
        summary="Add links and sections to a place",
        description="Adds links and section headings to a place's sidebar. A section heading groups the links after it, up to the next heading, so add a heading and then its links in one call.",
    )
    @action(detail=False, methods=["post"], url_path=f"places/{PLACE_ID}/items")
    def add_place_items(self, request: Request, place_id: str, **kwargs) -> Response:
        user = self._places_user()
        data = request.validated_data
        with _place_errors():
            place = api.add_place_items(
                team=self.team,
                user_id=user.id,
                place_id=place_id,
                items=[_draft(item) for item in data["items"]],
                position=data.get("position"),
            )
        return Response(PlaceSerializer(place).data)

    @validated_request(
        request_serializer=UpdatePlaceItemSerializer,
        responses={200: OpenApiResponse(response=PlaceSerializer), 404: PLACES_NOT_FOUND},
        summary="Change or remove a link or section",
        description="PATCH renames a link or a section heading, or changes a link's icon. DELETE removes it from the place. Removing a heading keeps its links.",
    )
    @action(detail=False, methods=["patch", "delete"], url_path=f"places/{PLACE_ID}/items/{ITEM_ID}")
    def place_item(self, request: Request, place_id: str, item_id: str, **kwargs) -> Response:
        user = self._places_user()
        with _place_errors():
            if request.method == "DELETE":
                place = api.remove_place_item(team=self.team, user_id=user.id, place_id=place_id, item_id=item_id)
            else:
                place = api.update_place_item(
                    team=self.team,
                    user_id=user.id,
                    place_id=place_id,
                    item_id=item_id,
                    changes=dict(request.validated_data),
                )
        return Response(PlaceSerializer(place).data)

    @validated_request(
        request_serializer=MovePlaceItemSerializer,
        responses={200: OpenApiResponse(response=PlaceSerializer), 404: PLACES_NOT_FOUND},
        summary="Move or copy a link or section",
        description="Reorders an item inside its place, or moves or copies it to another place. Returns the place it lands in.",
    )
    @action(detail=False, methods=["post"], url_path=f"places/{PLACE_ID}/items/{ITEM_ID}/move")
    def move_place_item(self, request: Request, place_id: str, item_id: str, **kwargs) -> Response:
        user = self._places_user()
        data = request.validated_data
        with _place_errors():
            place = api.move_place_item(
                team=self.team,
                user_id=user.id,
                place_id=place_id,
                item_id=item_id,
                to_place_id=data.get("to_place_id"),
                position=data.get("position"),
                copy=data["copy"],
            )
        return Response(PlaceSerializer(place).data)

    @validated_request(
        responses={200: OpenApiResponse(response=PlaceIconsSerializer), 404: PLACES_NOT_FOUND},
        summary="List the icons a place or link can show",
        description="Every icon key with what it shows. Pick a key from here before you set an icon.",
    )
    @action(detail=False, methods=["get"], url_path="places/icons")
    def place_icons(self, request: Request, **kwargs) -> Response:
        self._places_user()
        icons = [{"key": icon.value, "label": icon.label} for icon in PlaceIcon]
        return Response(PlaceIconsSerializer({"icons": icons}).data)

    @validated_request(
        request_serializer=SetPlaceIconSerializer,
        responses={
            200: OpenApiResponse(response=PlaceSerializer),
            400: OpenApiResponse(description="Invalid input."),
            404: PLACES_NOT_FOUND,
        },
        summary="Change the icon of a place or a link",
        description="Sets the icon of a place's tile on the rail, or of one link in its sidebar when item_id is given. Leave icon out to go back to the default icon.",
    )
    @action(detail=False, methods=["put"], url_path=f"places/{PLACE_ID}/icon")
    def set_place_icon(self, request: Request, place_id: str, **kwargs) -> Response:
        user = self._places_user()
        data = request.validated_data
        icon = data.get("icon")
        with _place_errors():
            place = api.set_place_icon(
                team=self.team,
                user_id=user.id,
                place_id=place_id,
                item_id=data.get("item_id"),
                icon=PlaceIcon(icon) if icon else None,
            )
        return Response(PlaceSerializer(place).data)

    @validated_request(
        request_serializer=RailDisplaySerializer,
        responses={200: OpenApiResponse(response=PlacesSerializer), 404: PLACES_NOT_FOUND},
        summary="Show the rail with or without labels",
        description="Sets whether the rail shows icons with labels, or only icons in a narrower rail.",
    )
    @action(detail=False, methods=["put"], url_path="places/display")
    def set_places_display(self, request: Request, **kwargs) -> Response:
        user = self._places_user()
        saved = api.set_rail_display(
            team=self.team, user_id=user.id, rail_display=RailDisplay(request.validated_data["rail_display"])
        )
        return Response(PlacesSerializer(saved).data)

    @validated_request(
        responses={200: OpenApiResponse(response=PlacesSerializer), 404: PLACES_NOT_FOUND},
        summary="Reset the rail to the default places",
        description="Removes every custom place and change. The person gets the default places the next time PostHog loads.",
    )
    @action(detail=False, methods=["post"], url_path="places/reset")
    def reset_places(self, request: Request, **kwargs) -> Response:
        user = self._places_user()
        return Response(PlacesSerializer(api.reset_places(team=self.team, user_id=user.id)).data)


def _draft(item: dict) -> contracts.PlaceItemDraft:
    return contracts.PlaceItemDraft(
        kind=PlaceItemKind(item["kind"]),
        label=item["label"],
        href=item.get("href"),
        type=item.get("type"),
        icon=item.get("icon"),
    )
