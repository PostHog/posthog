from types import SimpleNamespace

from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from parameterized import parameterized

from products.replay_vision.backend.queries import recent_recordings
from products.replay_vision.backend.queries.recent_recordings import has_recent_recordings

_TEAM = SimpleNamespace(id=987_654_321)


class TestHasRecentRecordings(SimpleTestCase):
    def setUp(self) -> None:
        cache.delete(recent_recordings._cache_key(_TEAM.id))
        self.addCleanup(cache.delete, recent_recordings._cache_key(_TEAM.id))

    @parameterized.expand(
        [
            ("recordings found", SimpleNamespace(results=[[1]]), True),
            ("no recordings", SimpleNamespace(results=[]), False),
            ("a failed check", RuntimeError("clickhouse is down"), None),
        ]
    )
    def test_the_answer_is_kept_so_the_next_read_does_not_query(self, _name, outcome, expected) -> None:
        with patch.object(recent_recordings, "execute_hogql_query", side_effect=[outcome]) as query:
            assert has_recent_recordings(_TEAM) is expected  # type: ignore[arg-type]
            assert has_recent_recordings(_TEAM) is expected  # type: ignore[arg-type]
        assert query.call_count == 1
