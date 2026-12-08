from unittest.mock import MagicMock

from django.test import SimpleTestCase

from parameterized import parameterized

from products.messaging.backend.provider_imports.push_devices import (
    ImportedPushDevice,
    PushChannels,
    PushTokenKind,
    route_device,
)

APNS = "ab" * 32
FCM = "fcm-1:APA91b-fake"
APP = MagicMock(name="com.example.app")
OTHER = MagicMock(name="com.other.app")
PROJECT = MagicMock(name="example-project")


class TestRouteDevice(SimpleTestCase):
    @parameterized.expand(
        [
            ("apple_device_of_the_channel_app", APNS, "com.example.app", {}, {"com.example.app": APP}, {}, APP, ""),
            ("apple_device_without_an_app", APNS, "", {}, {"com.example.app": APP}, {}, APP, ""),
            ("apple_device_of_another_app", APNS, "com.x", {}, {"com.example.app": APP}, {}, None, "other_app"),
            (
                "apple_device_picks_its_app",
                APNS,
                "com.other.app",
                {},
                {"a": APP, "com.other.app": OTHER},
                {},
                OTHER,
                "",
            ),
            ("apple_device_two_apps_no_name", APNS, "", {}, {"a": APP, "b": OTHER}, {}, None, "several_channels"),
            ("apple_device_only_firebase", APNS, "", {}, {}, {"p": PROJECT}, None, "no_channel"),
            ("firebase_ignores_the_app_name", FCM, "com.x", {}, {}, {"p": PROJECT}, PROJECT, ""),
            ("firebase_only_apple", FCM, "", {}, {"a": APP}, {}, None, "no_channel"),
            ("firebase_two_projects", FCM, "", {}, {}, {"p": PROJECT, "q": OTHER}, None, "several_channels"),
            ("installation_id", FCM, "", {"kind": PushTokenKind.FID}, {}, {"p": PROJECT}, None, "fid"),
            ("turned_off", FCM, "", {"enabled": False}, {}, {"p": PROJECT}, None, "disabled"),
            (
                "browser_endpoint",
                "https://fcm.googleapis.com/fcm/send/abc:APA91b",
                "",
                {},
                {},
                {"p": PROJECT},
                None,
                "web",
            ),
        ]
    )
    def test_route(
        self,
        _name: str,
        token: str,
        app_identifier: str,
        extra: dict,
        apns: dict,
        firebase: dict,
        channel: MagicMock | None,
        skipped: str,
    ) -> None:
        device = ImportedPushDevice(distinct_id="user-1", token=token, app_identifier=app_identifier, **extra)

        routed = route_device(device, PushChannels(apns=apns, firebase=firebase))

        assert (routed.channel, routed.skipped) == (channel, skipped)
