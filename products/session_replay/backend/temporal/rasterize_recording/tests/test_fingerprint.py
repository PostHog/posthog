from parameterized import parameterized

from products.session_replay.backend.facade.contracts import RasterizationActivityInput
from products.session_replay.backend.temporal.rasterize_recording.types import compute_params_fingerprint


class TestFingerprint:
    def _make_input(self, **overrides) -> RasterizationActivityInput:
        defaults = {
            "team_id": 1,
            "session_id": "s1",
            "recording_api_token": "tok",
            "s3_bucket": "posthog",
            "s3_key_prefix": "exports/mp4/team-1/task-1",
            "playback_speed": 4,
            "recording_fps": 24,
            "show_metadata_footer": False,
            "output_format": "mp4",
            "skip_inactivity": True,
            "mouse_tail": True,
        }
        defaults.update(overrides)
        return RasterizationActivityInput(**defaults)

    def test_stable_for_identical_inputs(self):
        a = self._make_input()
        b = self._make_input()
        assert compute_params_fingerprint(a) == compute_params_fingerprint(b)

    def test_excludes_destination_fields(self):
        a = self._make_input(s3_bucket="bucket-a", s3_key_prefix="prefix-a")
        b = self._make_input(s3_bucket="bucket-b", s3_key_prefix="prefix-b")
        assert compute_params_fingerprint(a) == compute_params_fingerprint(b)

    def test_excludes_team_and_session(self):
        a = self._make_input(team_id=1, session_id="s1")
        b = self._make_input(team_id=2, session_id="s2")
        assert compute_params_fingerprint(a) == compute_params_fingerprint(b)

    def test_excludes_recording_api_token(self):
        # The per-run token must not affect the cache key, or every render would be a cache miss.
        a = self._make_input(recording_api_token="token-a")
        b = self._make_input(recording_api_token="token-b")
        assert compute_params_fingerprint(a) == compute_params_fingerprint(b)

    @parameterized.expand(
        [
            ("playback_speed", {"playback_speed": 8}),
            ("recording_fps", {"recording_fps": 30}),
            ("trim", {"trim": 60.0}),
            ("show_metadata_footer", {"show_metadata_footer": True}),
            ("viewport_width", {"viewport_width": 1920}),
            ("viewport_height", {"viewport_height": 1080}),
            ("start_offset_s", {"start_offset_s": 5.0}),
            ("end_offset_s", {"end_offset_s": 30.0}),
            ("output_format", {"output_format": "webm"}),
            ("skip_inactivity", {"skip_inactivity": False}),
            ("mouse_tail", {"mouse_tail": False}),
            ("max_virtual_time", {"max_virtual_time": 600.0}),
        ]
    )
    def test_diverges_when_render_param_changes(self, _name, override):
        a = self._make_input()
        b = self._make_input(**override)
        assert compute_params_fingerprint(a) != compute_params_fingerprint(b)
