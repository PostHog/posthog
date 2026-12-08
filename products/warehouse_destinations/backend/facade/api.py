from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from posthog.credentials_service.callers import CredentialsCaller

from ..destinations.bigquery import client as _bigquery
from .destinations.bigquery import BigQueryClient


@asynccontextmanager
async def open_bigquery_client(
    *, team_id: int, integration_id: int, caller: CredentialsCaller
) -> AsyncIterator[BigQueryClient]:
    async with await _bigquery.BigQueryClient.create_from_integration(
        team_id=team_id, integration_id=integration_id, caller=caller
    ) as client:
        yield client
