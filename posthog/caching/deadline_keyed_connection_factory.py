from typing import Any

from django_redis.pool import ConnectionFactory
from redis import ConnectionPool


class DeadlineKeyedConnectionFactory(ConnectionFactory):
    # Django Redis keys pools by URL alone, so an alias would otherwise run on the socket deadlines of whichever alias
    # opened that URL first. Keying by the deadlines too gives each deadline setting its own pool.
    _deadline_pools: dict[tuple[str, float | None, float | None], ConnectionPool] = {}

    def get_or_create_connection_pool(self, params: dict[str, Any]) -> ConnectionPool:
        key = (params["url"], params.get("socket_connect_timeout"), params.get("socket_timeout"))
        if key not in self._deadline_pools:
            self._deadline_pools[key] = self.get_connection_pool(params)
        return self._deadline_pools[key]
