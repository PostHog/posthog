import asyncio

from unittest.mock import ANY, AsyncMock, patch

from django.conf import settings
from django.test.testcases import SimpleTestCase, TestCase

import redis
import fakeredis
from parameterized import parameterized

from posthog.redis import TEST_clear_clients, _client_map, _loop_clients, get_async_client, get_client
from posthog.utils import get_redis_queue_depth


class TestRedis(TestCase):
    def setUp(self) -> None:
        super().setUp()
        TEST_clear_clients()
        _loop_clients.clear()

    @patch("fakeredis.FakeRedis")
    def test_redis_client_is_created(self, mock_fakeredis):
        from unittest.mock import Mock

        mock_instance = Mock()
        mock_fakeredis.return_value = mock_instance

        with self.settings(REDIS_URL="redis://mocked:6379"):
            client = get_client()

        assert client == mock_instance
        assert _client_map == {
            "redis://mocked:6379": mock_instance,
        }
        mock_fakeredis.assert_called_once()

    def test_redis_client_uses_given_url(self):
        with self.settings(REDIS_URL="redis://mocked:6379"):
            assert get_client("redis://other:6379")

        assert _client_map == {
            "redis://other:6379": ANY,
        }

    def test_redis_client_is_cached_between_calls(self):
        # Test sync client caching
        with patch("fakeredis.FakeRedis", wraps=fakeredis.FakeRedis) as spy_fakeredis:
            with self.settings(REDIS_URL="redis://mocked:6379"):
                # Ask for the client, none cached, create one
                assert get_client()
                spy_fakeredis.assert_called_once()
                spy_fakeredis.reset_mock()
                # Ask once more, for the same URL, get cached one
                assert get_client()
                spy_fakeredis.assert_not_called()
                # Ask for a different URL, create a new one
                assert get_client("redis://other:6379")
                spy_fakeredis.assert_called_once()

    def test_async_redis_client_is_cached_between_calls_test_mode(self):
        # Test async client caching in test mode (simple caching)
        with self.settings(REDIS_URL="redis://mocked:6379"):
            # Ask for the client, none cached, create one
            client1 = get_async_client()
            assert client1 is not None

            # Ask once more, for the same URL, get cached one (should be same instance)
            client2 = get_async_client()
            assert client2 is client1  # Should be same instance due to caching

            # Ask for a different URL, create a new one
            client3 = get_async_client("redis://other:6379")
            assert client3 is not client1  # Should be different instance

    def test_async_redis_client_production_behavior(self):
        # Test the production behavior with per-loop caching
        with patch("redis.asyncio.from_url") as mock_from_url:
            # Return different mock objects for each call
            mock_client1 = AsyncMock()
            mock_client2 = AsyncMock()
            mock_from_url.side_effect = [mock_client1, mock_client2]

            with self.settings(TEST=False, REDIS_URL="redis://mocked:6379"):

                async def runner():
                    # Within the same loop, should get same instance
                    c1 = get_async_client()
                    c2 = get_async_client()
                    self.assertIs(c1, c2)
                    return c1

                # Run in two different event loops
                client1 = asyncio.run(runner())
                client2 = asyncio.run(runner())

                # Different loops should get different client instances
                self.assertIsNot(client1, client2)
                # Should have been called twice (once per loop)
                self.assertEqual(mock_from_url.call_count, 2)
                # Socket timeouts must be passed through so a hung Redis can't block a worker forever
                mock_from_url.assert_any_call(
                    "redis://mocked:6379",
                    db=0,
                    socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
                    socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS,
                    retry=ANY,
                    retry_on_error=[redis.exceptions.ConnectionError, redis.exceptions.TimeoutError],
                )

    def test_sync_redis_client_passes_socket_timeouts(self):
        # Guard that the sync production client is built with socket timeouts (regression: a hung
        # Redis node blocking a web worker indefinitely)
        with patch("redis.from_url") as mock_from_url:
            with self.settings(TEST=False, REDIS_URL="redis://mocked:6379"):
                get_client()

            mock_from_url.assert_called_once_with(
                "redis://mocked:6379",
                db=0,
                socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
                socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS,
            )

    def test_sync_redis_client_can_use_shorter_socket_timeouts(self):
        with self.settings(
            TEST=False,
            REDIS_URL=(
                "rediss://synthetic-user:synthetic-password@example.com:6380/3"
                "?socket_timeout=20&socket_connect_timeout=20&decode_responses=1"
            ),
        ):
            clients = (
                get_client(),
                get_client(socket_timeout=0.2),
                get_client(socket_connect_timeout=0.2),
                get_client(socket_timeout=0.2, socket_connect_timeout=0.2),
            )
            for client in clients:
                self.addCleanup(client.close)
            connections = [client.connection_pool.make_connection() for client in clients]
            self.assertEqual(
                [(conn.socket_timeout, conn.socket_connect_timeout) for conn in connections],
                [(20, 20), (0.2, 20), (20, 0.2), (0.2, 0.2)],
            )
            for connection in connections:
                self.assertIsInstance(connection, redis.SSLConnection)
                self.assertEqual(connection.host, "example.com")
                self.assertEqual(connection.db, 3)
                self.assertEqual(connection.username, "synthetic-user")
                self.assertTrue(connection.encoder.decode_responses)
            self.assertIs(get_client(socket_timeout=0.2), clients[1])
            explicit_connect = get_client(
                socket_timeout=0.2, socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS
            )
            self.addCleanup(explicit_connect.close)
            self.assertIsNot(explicit_connect, clients[1])
            self.assertEqual(
                explicit_connect.connection_pool.make_connection().socket_connect_timeout,
                settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS,
            )

    def test_same_loop_returns_cached_client_test_mode(self):
        """In test mode, calling get_async_client twice returns the same cached instance."""

        async def runner():
            c1 = get_async_client("redis://mocked:6379")
            c2 = get_async_client("redis://mocked:6379")
            self.assertIs(c1, c2)

        asyncio.run(runner())

    def test_different_loops_get_same_cached_client_test_mode(self):
        """In test mode, different event-loops get the same cached client for simplicity."""

        async def get_client():
            return get_async_client("redis://mocked:6379")

        c1 = asyncio.run(get_client())
        c2 = asyncio.run(get_client())

        # In test mode with simple caching, same URL returns same instance
        self.assertIs(c1, c2)


class TestCeleryBrokerClient(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        TEST_clear_clients()

    @parameterized.expand(
        [
            ("broker_url", None, "redis://broker-only:6379"),
            ("read_url_takes_precedence", "redis://drain-read:6379", "redis://drain-read:6379"),
        ]
    )
    def test_queue_depth_reads_the_broker_not_redis_url(
        self, _name: str, broker_read_url: str | None, consumed_url: str
    ) -> None:
        with self.settings(
            REDIS_URL="redis://app:6379",
            CELERY_BROKER_URL="redis://broker-only:6379",
            CELERY_BROKER_READ_URL=broker_read_url,
        ):
            for client in (get_client(), get_client(consumed_url)):
                client.flushall()
            get_client().lpush("celery", "on-app-redis")
            get_client(consumed_url).lpush("celery", "task-1", "task-2")

            assert get_redis_queue_depth() == 2
