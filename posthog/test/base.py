import re
import copy
import json
import time
import uuid
import inspect
import logging
import datetime as dt
import resource
import threading
import dataclasses
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, ExitStack, contextmanager
from functools import wraps
from http.cookies import SimpleCookie
from typing import Any, Optional, Union, cast

import pytest
import unittest
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

import sqlparse
from clickhouse_driver.errors import ServerException
from clickhouse_pool import ChPool
from clickhouse_pool.pool import TooManyConnections
from rest_framework.test import (
    APITestCase as DRFTestCase,
    APITransactionTestCase,
)
from syrupy.extensions.amber import AmberSnapshotExtension

from posthog.hogql import (
    ast,
    query as hogql_query_module,
)
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.sources_cache import clear_sources_cache
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.team_first_prewhere import _events_last_year_cache, _recent_events_last_year
from posthog.hogql.visitor import clone_expr

from posthog import rate_limit, redis
from posthog.clickhouse.adhoc_events_deletion import (
    ADHOC_EVENTS_DELETION_TABLE_SQL,
    DROP_ADHOC_EVENTS_DELETION_TABLE_SQL,
)
from posthog.clickhouse.cleanup_snapshots import CLEANUP_SNAPSHOT_TABLE_SQL, DROP_CLEANUP_SNAPSHOT_TABLE_SQL
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import get_client_from_pool
from posthog.clickhouse.client.deferred_setup import clickhouse_test_setup
from posthog.clickhouse.cluster import ON_CLUSTER_CLAUSE
from posthog.clickhouse.custom_metrics import (
    CREATE_CUSTOM_METRICS_COUNTER_EVENTS_TABLE,
    CREATE_CUSTOM_METRICS_COUNTERS_VIEW,
    CUSTOM_METRICS_EVENTS_RECENT_LAG_VIEW,
    CUSTOM_METRICS_REPLICATION_QUEUE_VIEW,
    CUSTOM_METRICS_TEST_VIEW,
    CUSTOM_METRICS_VIEW,
    TRUNCATE_CUSTOM_METRICS_COUNTER_EVENTS_TABLE,
)
from posthog.clickhouse.materialized_columns import MaterializedColumn
from posthog.clickhouse.plugin_log_entries import TRUNCATE_PLUGIN_LOG_ENTRIES_TABLE_SQL
from posthog.clickhouse.preaggregation.sql import (
    DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE_SQL,
    DROP_PREAGGREGATION_RESULTS_TABLE_SQL,
    DROP_SHARDED_PREAGGREGATION_RESULTS_TABLE_SQL,
    SHARDED_PREAGGREGATION_RESULTS_TABLE_SQL,
)
from posthog.clickhouse.query_log_archive import (
    DISTRIBUTED_QUERY_LOG_ARCHIVE_OPS_TABLE_SQL,
    QUERY_LOG_ARCHIVE_V3_BUFFER_TABLE_SQL,
    QUERY_LOG_ARCHIVE_V3_MV_SQL,
    SHARDED_QUERY_LOG_ARCHIVE_V3_TABLE_SQL,
    WRITABLE_QUERY_LOG_ARCHIVE_V3_TABLE_SQL,
)
from posthog.clickhouse.replay_metadata_purge import (
    DROP_REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL,
    REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL,
)
from posthog.cloud_utils import TEST_clear_instance_license_cache
from posthog.dataclasses import frozen
from posthog.errors import CHQueryErrorUnknownTable
from posthog.helpers.two_factor_session import code_based_verification_token_generator
from posthog.hogql_queries.ai.ai_table_resolver import AI_EVENT_NAMES as _AI_EVENT_TYPES
from posthog.hogql_queries.paginators import HogQLHasMorePaginator
from posthog.ip_restrictions import get_ip_restrictions_for_principal
from posthog.models import Organization, Team, User
from posthog.models.ai_events.sql import TRUNCATE_AI_EVENTS_TABLE_SQL
from posthog.models.channel_type.sql import (
    CHANNEL_DEFINITION_DATA_SQL,
    CHANNEL_DEFINITION_DICTIONARY_SQL,
    CHANNEL_DEFINITION_TABLE_SQL,
    DROP_CHANNEL_DEFINITION_DICTIONARY_SQL,
    DROP_CHANNEL_DEFINITION_TABLE_SQL,
)
from posthog.models.event.sql import (
    DISTRIBUTED_EVENTS_JSON_TABLE,
    DISTRIBUTED_EVENTS_JSON_TABLE_SQL,
    DISTRIBUTED_EVENTS_TABLE_SQL,
    DROP_DISTRIBUTED_EVENTS_TABLE_SQL,
    DROP_EVENTS_TABLE_SQL,
    EVENTS_JSON_DATA_TABLE,
    EVENTS_JSON_TABLE_SQL,
    EVENTS_TABLE_SQL,
    TRUNCATE_EVENTS_JSON_RECENT_TABLE_SQL,
    TRUNCATE_EVENTS_RECENT_TABLE_SQL,
    WRITABLE_EVENTS_DATA_TABLE,
    WRITABLE_EVENTS_JSON_TABLE,
    WRITABLE_EVENTS_JSON_TABLE_SQL,
    WRITABLE_EVENTS_TABLE_SQL,
)
from posthog.models.event.util import ZERO_DATE, _resolve_person_for_bulk_event, bulk_create_events
from posthog.models.exchange_rate.sql import (
    EXCHANGE_RATE_DATA_BACKFILL_SQL,
    EXCHANGE_RATE_DICTIONARY_SQL,
    EXCHANGE_RATE_TABLE_NAME,
    EXCHANGE_RATE_TABLE_SQL,
)
from posthog.models.flag_evaluations.sql import (
    DISTRIBUTED_FLAG_EVALUATIONS_JSON_TABLE_SQL,
    DISTRIBUTED_FLAG_EVALUATIONS_TABLE_SQL,
    DROP_FLAG_EVALUATIONS_JSON_PROXY_TABLES_SQL,
    DROP_FLAG_EVALUATIONS_JSON_TABLE_SQL,
    DROP_FLAG_EVALUATIONS_PROXY_TABLES_SQL,
    DROP_FLAG_EVALUATIONS_TABLE_SQL,
    FLAG_EVALUATIONS_JSON_TABLE_SQL,
    FLAG_EVALUATIONS_TABLE_SQL,
    WRITABLE_FLAG_EVALUATIONS_JSON_TABLE_SQL,
    WRITABLE_FLAG_EVALUATIONS_TABLE_SQL,
)
from posthog.models.group.sql import TRUNCATE_GROUPS_TABLE_SQL
from posthog.models.instance_setting import get_instance_setting
from posthog.models.organization import OrganizationMembership
from posthog.models.person.sql import (
    DROP_PERSON_TABLE_SQL,
    PERSONS_TABLE_SQL,
    TRUNCATE_PERSON_DISTINCT_ID2_TABLE_SQL,
    TRUNCATE_PERSON_DISTINCT_ID_OVERRIDES_TABLE_SQL,
    TRUNCATE_PERSON_DISTINCT_ID_TABLE_SQL,
    TRUNCATE_PERSON_STATIC_COHORT_TABLE_SQL,
)
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.precalculated_events.sql import (
    DROP_PRECALCULATED_EVENTS_DISTRIBUTED_TABLE_SQL,
    DROP_PRECALCULATED_EVENTS_KAFKA_TABLE_SQL,
    DROP_PRECALCULATED_EVENTS_MV_SQL,
    DROP_PRECALCULATED_EVENTS_SHARDED_TABLE_SQL,
    DROP_PRECALCULATED_EVENTS_WRITABLE_TABLE_SQL,
    KAFKA_PRECALCULATED_EVENTS_TABLE_SQL,
    PRECALCULATED_EVENTS_DISTRIBUTED_TABLE_SQL,
    PRECALCULATED_EVENTS_MV_SQL,
    PRECALCULATED_EVENTS_SHARDED_TABLE_SQL,
    PRECALCULATED_EVENTS_WRITABLE_TABLE_SQL,
)
from posthog.models.precalculated_person_properties.sql import (
    DROP_PRECALCULATED_PERSON_PROPERTIES_DISTRIBUTED_TABLE_SQL,
    DROP_PRECALCULATED_PERSON_PROPERTIES_KAFKA_TABLE_SQL,
    DROP_PRECALCULATED_PERSON_PROPERTIES_MV_SQL,
    DROP_PRECALCULATED_PERSON_PROPERTIES_SHARDED_TABLE_SQL,
    DROP_PRECALCULATED_PERSON_PROPERTIES_WRITABLE_TABLE_SQL,
    KAFKA_PRECALCULATED_PERSON_PROPERTIES_TABLE_SQL,
    PRECALCULATED_PERSON_PROPERTIES_DISTRIBUTED_TABLE_SQL,
    PRECALCULATED_PERSON_PROPERTIES_MV_SQL,
    PRECALCULATED_PERSON_PROPERTIES_SHARDED_TABLE_SQL,
    PRECALCULATED_PERSON_PROPERTIES_WRITABLE_TABLE_SQL,
)
from posthog.models.project import Project
from posthog.models.raw_sessions.sessions_v2 import (
    DISTRIBUTED_RAW_SESSIONS_TABLE_SQL,
    DROP_RAW_SESSION_DISTRIBUTED_TABLE_SQL,
    DROP_RAW_SESSION_MATERIALIZED_VIEW_SQL,
    DROP_RAW_SESSION_SHARDED_TABLE_SQL,
    DROP_RAW_SESSION_VIEW_SQL,
    DROP_RAW_SESSION_WRITABLE_TABLE_SQL,
    RAW_SESSIONS_CREATE_OR_REPLACE_VIEW_SQL,
    RAW_SESSIONS_TABLE_MV_SQL,
    RAW_SESSIONS_TABLE_SQL,
    WRITABLE_RAW_SESSIONS_TABLE_SQL,
)
from posthog.models.raw_sessions.sessions_v3 import (
    DISTRIBUTED_RAW_SESSIONS_TABLE_SQL_V3,
    DROP_RAW_SESSION_DISTRIBUTED_TABLE_SQL_V3,
    DROP_RAW_SESSION_MATERIALIZED_VIEW_RECORDINGS_SQL_V3,
    DROP_RAW_SESSION_MATERIALIZED_VIEW_SQL_V3,
    DROP_RAW_SESSION_SHARDED_TABLE_SQL_V3,
    DROP_RAW_SESSION_VIEW_SQL_V3,
    DROP_RAW_SESSION_WRITABLE_TABLE_SQL_V3,
    RAW_SESSIONS_CREATE_OR_REPLACE_VIEW_SQL_V3,
    RAW_SESSIONS_TABLE_MV_RECORDINGS_SQL_V3,
    RAW_SESSIONS_TABLE_MV_SQL_V3,
    SHARDED_RAW_SESSIONS_TABLE_SQL_V3,
    WRITABLE_RAW_SESSIONS_TABLE_SQL_V3,
)
from posthog.models.sessions.sql import (
    DISTRIBUTED_SESSIONS_TABLE_SQL,
    DROP_SESSION_MATERIALIZED_VIEW_SQL,
    DROP_SESSION_TABLE_SQL,
    DROP_SESSION_VIEW_SQL,
    SESSIONS_TABLE_MV_SQL,
    SESSIONS_TABLE_SQL,
    SESSIONS_VIEW_SQL,
)
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.models.web_preaggregated.sql import (
    DROP_WEB_BOUNCES_SQL,
    DROP_WEB_BOUNCES_STAGING_SQL,
    DROP_WEB_STATS_SQL,
    DROP_WEB_STATS_STAGING_SQL,
    WEB_BOUNCES_SQL,
    WEB_STATS_SQL,
)
from posthog.models.web_preaggregated.team_selection import (
    DROP_WEB_PRE_AGGREGATED_TEAM_SELECTION_DICTIONARY_SQL,
    DROP_WEB_PRE_AGGREGATED_TEAM_SELECTION_TABLE_SQL,
    WEB_PRE_AGGREGATED_TEAM_SELECTION_DATA_SQL,
    WEB_PRE_AGGREGATED_TEAM_SELECTION_DICTIONARY_SQL,
    WEB_PRE_AGGREGATED_TEAM_SELECTION_TABLE_SQL,
)
from posthog.organization_caching import access_cache
from posthog.test import flush_lock_guard
from posthog.test.assert_faster_than import assert_faster_than

from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.models.sql import TRUNCATE_COHORTPEOPLE_TABLE_SQL
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.event_definitions.backend.sql import DROP_PROPERTY_DEFINITIONS_TABLE_SQL, PROPERTY_DEFINITIONS_TABLE_SQL
from products.product_analytics.backend.facade.models import Insight
from products.session_replay.backend.facade.clickhouse import (
    DISTRIBUTED_SESSION_REPLAY_EVENTS_TABLE_SQL,
    DROP_KAFKA_SESSION_REPLAY_EVENTS_TABLE_SQL,
    DROP_SESSION_REPLAY_EVENTS_TABLE_SQL,
    KAFKA_SESSION_REPLAY_EVENTS_TABLE_SQL,
    SESSION_REPLAY_EVENTS_TABLE_SQL,
)

events_cache_tests: list[dict[str, Any]] = []

from posthog.test.persons import stage_person_for_bulk_create  # noqa: E402

# Expand string diffs
unittest.util._MAX_LENGTH = 2000  # type: ignore


def _get_decorated_class_body_locals() -> dict[str, Any]:
    helper_frame = inspect.currentframe()
    decorator_frame = helper_frame.f_back if helper_frame is not None else None
    class_body_frame = decorator_frame.f_back if decorator_frame is not None else None
    if class_body_frame is None or "__qualname__" not in class_body_frame.f_locals:
        raise RuntimeError("Test variant decorators must be applied to a method inside a class body")
    return class_body_frame.f_locals


def clean_varying_query_parts(query, replace_all_numbers):
    # :TRICKY: team_id changes every test, avoid it messing with snapshots.
    if replace_all_numbers:
        query = re.sub(r"(\"?) = \d+", r"\1 = 99999", query)
        query = re.sub(r"(\"?) (in|IN) \(\d+(, ?\d+)*\)", r"\1 \2 (1, 2, 3, 4, 5 /* ... */)", query)
        query = re.sub(r"(\"?) (in|IN) \[\d+(, ?\d+)*\]", r"\1 \2 [1, 2, 3, 4, 5 /* ... */]", query)
        # Handle nested tuples: IN ((1, 2), (3, 4)) -> IN ((1, 2) /* ... */)
        query = re.sub(
            r"(in|IN) \(\(\d+(, ?\d+)*\)(, ?\(\d+(, ?\d+)*\))*\)",
            r"\1 ((1, 2) /* ... */)",
            query,
        )
        # replace "uuid" IN ('00000000-0000-4000-8000-000000000001'::uuid) effectively:
        query = re.sub(
            r"\"uuid\" (in|IN) \('[0-9a-f-]{36}'(::uuid)?(, '[0-9a-f-]{36}'(::uuid)?)*\)",
            r""""uuid" \1 ('00000000-0000-0000-0000-000000000000'::uuid, '00000000-0000-0000-0000-000000000001'::uuid /* ... */)\n""",
            query,
        )
        # A JSON containment filter on an id, such as '{"insight_id": 4}'::jsonb.
        query = re.sub(r"('\{\"\w+_id\": )\d+(\}'::jsonb)", r"\g<1>99999\2", query)
        query = re.sub(r"'[0-9a-f]{32}'::uuid", r"'00000000000000000000000000000000'::uuid", query)
        query = re.sub(r"'[0-9a-f-]{36}'::uuid", r"'00000000-0000-0000-0000-000000000000'::uuid", query)
        query = re.sub(
            r"'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'",
            r"'00000000-0000-0000-0000-000000000000'",
            query,
        )
        query = re.sub(
            r".\"ref\" = '([0-9a-f]{32}|[0-9a-f-]{36}|[0-9]+|[A-Za-z0-9\_\-]+)'", """."ref" = '0001'""", query
        )
        # The pattern allows one level of nested parentheses inside the lock call.
        query = re.sub(
            r"pg_(?:try_)?advisory_\w+\((?:[^()']|'[^']*'|\([^()]*\))*\)",
            lambda lock_call: re.sub(r"\d+", "99999", lock_call.group(0)),
            query,
        )
    else:
        query = re.sub(r"(team|project|cohort)_id(\"?) = \d+", r"\1_id\2 = 99999", query)
        query = re.sub(
            r"(team|project|cohort)_id(\"?) (in|IN) \(\d+(, ?\d+)*\)", r"\1_id\2 \3 (1, 2, 3, 4, 5 /* ... */)", query
        )
        query = re.sub(
            r"(team|project|cohort)_id(\"?) (in|IN) \[\d+(, ?\d+)*\]", r"\1_id\2 \3 [1, 2, 3, 4, 5 /* ... */]", query
        )
        query = re.sub(r"\d+ (as|AS) (team|project|cohort)_id(\"?)", r"99999 \1 \2_id\3", query)

    # feature flag conditions use primary keys as columns in queries, so replace those always
    query = re.sub(r"flag_\d+_condition", r"flag_X_condition", query)
    query = re.sub(r"flag_\d+_super_condition", r"flag_X_super_condition", query)

    # event uuid point lookups (error tracking first/last event fetch) embed random fixture uuids
    query = re.sub(
        r"in\(((?:\w+\.)?uuid), \['[0-9a-f-]{36}'(?:, '[0-9a-f-]{36}')*\]\)",
        r"in(\1, ['00000000-0000-0000-0000-000000000000' /* ... */])",
        query,
    )

    # Both replay gate columns embed feature flag IDs in their containment probes, the linked
    # flag directly and a trigger group nested inside `conditions.flag`. Normalize every one.
    query = re.sub(
        r"""session_recording_(?:linked_flag|trigger_groups)" @> '[^']*'""",
        lambda probe: re.sub(r'"id": \d+', '"id": 99999', probe.group(0)),
        query,
    )

    # remove version suffix from funnel UDFs
    query = re.sub(r"aggregate_funnel(_(?:array|cohort))?(_trends)?(_json)?_v\d+", r"aggregate_funnel\1\2\3", query)

    # replace django cursors
    query = re.sub(r"_django_curs_[0-9sync_]*\"", r'_django_curs_X"', query)

    # hog ql checks some ids differently
    query = re.sub(
        r"equals\(([^.]+\.)?((team|project|cohort)_id)?, \d+\)",
        r"equals(\1\2, 99999)",
        query,
    )

    # replace survey uuids
    # replace arrays like "survey_id in ['017e12ef-9c00-0000-59bf-43ddb0bddea6', '017e12ef-9c00-0001-6df6-2cf1f217757f']"
    query = re.sub(
        r"survey_id in \['[0-9a-f-]{36}'(, '[0-9a-f-]{36}')*\]",
        r"survey_id in ['00000000-0000-0000-0000-000000000000', '00000000-0000-0000-0000-000000000001' /* ... */]",
        query,
    )

    # replace arrays like "survey_id in ['017e12ef-9c00-0000-59bf-43ddb0bddea6', '017e12ef-9c00-0001-6df6-2cf1f217757f']"
    query = re.sub(
        r"\"posthog_survey_actions\"\.\"survey_id\" IN \('[^']+'::uuid(, '[^']+'::uuid)*\)",
        r"'posthog_survey_actions'.'survey_id' IN ('00000000-0000-0000-0000-000000000000'::uuid, '00000000-0000-0000-0000-000000000001'::uuid, /* ... */])",
        query,
    )

    # replace session uuids
    # replace arrays like "in(s.session_id, ['ea376ce0-d365-4c75-8015-0407e71a1a28'])"
    query = re.sub(
        r"in\((?:s\.)?session_id, \['[0-9a-f-]{36}'(, '[0-9a-f-]{36}')*\]\)",
        r"in(s.session_id, ['00000000-0000-0000-0000-000000000000', '00000000-0000-0000-0000-000000000001' /* ... */]",
        query,
    )

    #### Cohort replacements
    # replace cohort id lists in queries too
    query = re.sub(
        r"in\(([^,]*cohort_id),\s*\[(\d+(?:,\s*\d+)*)]\)",
        r"in(\1, [1, 2, 3, 4, 5 /* ... */])",
        query,
    )
    # replace explicit timestamps in cohort queries
    query = re.sub(
        r"timestamp > '20\d\d-\d\d-\d\d \d\d:\d\d:\d\d'", r"timestamp > 'explicit_redacted_timestamp'", query
    )
    # and where the HogQL doesn't match the above

    # Often we use a now from python to upper bound event times.
    # Replace all dates that could be today in any timezone with "today"
    today = dt.datetime.now(dt.UTC)
    yesterday = today - dt.timedelta(days=1)
    tomorrow = today + dt.timedelta(days=1)
    days_to_sub = "|".join([x.strftime("%Y-%m-%d") for x in [yesterday, today, tomorrow]])
    query = re.sub(
        rf"toDateTime64\('({days_to_sub}) \d\d:\d\d:\d\d.\d+', 6, '(.+?)'\)",
        r"toDateTime64('today', 6, '\2')",
        query,
    )

    # KLUDGE we tend not to replace dates in tests so trying to avoid replacing every date here
    # replace all dates where the date is
    if (
        "equals(argMax(person_distinct_id_overrides.is_deleted" in query
        or "equals(tupleElement(argMax(tuple(person_distinct_id_overrides.is_deleted" in query
        or "INSERT INTO cohortpeople" in query
    ):
        # those tests have multiple varying dates like toDateTime64('2025-01-08 00:00:00.000000', 6, 'UTC')
        query = re.sub(
            r"toDateTime64\('20\d\d-\d\d-\d\d \d\d:\d\d:\d\d.\d+', 6, '(.+?)'\)",
            r"toDateTime64('explicit_redacted_timestamp', 6, '\1')",
            query,
        )

    # replace cohort generated conditions
    query = re.sub(
        r"_condition_\d+_level",
        r"_condition_X_level",
        query,
    )

    # replace cohort tuples
    # like (tuple(cohortpeople.cohort_id, cohortpeople.version), [(35, 0)])
    query = re.sub(
        r"\(tuple\((.*)\.cohort_id, (.*)\.version\), \[(\(\d+, \d+\)(?:, \(\d+, \d+\))*)\]\)",
        r"(tuple(\1.cohort_id, \2.version), [(99999, 0)])",
        query,
    )
    #### Cohort replacements end

    # Replace organization_id and notebook_id lookups, for postgres
    query = re.sub(
        rf"""("organization_id"|"posthog_organization"\."id"|"posthog_notebook"."id") = '[^']+'::uuid""",
        r"""\1 = '00000000-0000-0000-0000-000000000000'::uuid""",
        query,
    )
    query = re.sub(
        rf"""("organization_id"|"posthog_organization"\."id"|"posthog_notebook"."id") IN \('[^']+'::uuid\)""",
        r"""\1 IN ('00000000-0000-0000-0000-000000000000'::uuid)""",
        query,
    )

    # Replace notebook short_id lookups, for postgres
    query = re.sub(
        r"\"posthog_notebook\".\"short_id\" = '[a-zA-Z0-9]{8}'",
        '"posthog_notebook"."short_id" = \'00000000\'',
        query,
    )

    # Replace person id (when querying session recording replay events)
    query = re.sub(
        "and person_id = '[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}'",
        r"AND person_id = '00000000-0000-0000-0000-000000000000'",
        query,
        flags=re.IGNORECASE,
    )

    # HogQL person id in session recording queries
    # ifNull(equals(s__pdi.person_id, '0176be33-0398-0091-ec89-570d7768f2f4'), 0))
    # ifNull(equals(person_distinct_ids__person.id, '0176be33-0398-000c-0772-f78c97593bdd'), 0))))
    # equals(events.person_id, '0176be33-0398-0060-abed-8da43384e020')
    query = re.sub(
        r"equals\(([^.]+[._])?person.id, '[0-9a-f-]{36}'\)",
        r"equals(\1person_id, '00000000-0000-0000-0000-000000000000')",
        query,
    )

    # equals(if(not(empty(events__override.distinct_id)), events__override.person_id, events.person_id), '0176be33-0398-0090-a0e7-7cd9139f8089')
    query = re.sub(
        r"events__override.person_id, events.person_id\), '[0-9a-f-]{36}'\)",
        r"events__override.person_id, events.person_id), '00000000-0000-0000-0000-000000000000')",
        query,
    )
    query = re.sub(
        "and current_person_id = '[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}'",
        r"AND current_person_id = '00000000-0000-0000-0000-000000000000'",
        query,
        flags=re.IGNORECASE,
    )

    # Replace tag id lookups for postgres
    query = re.sub(
        rf"""("posthog_tag"\."id") IN \(('[^']+'::uuid)+(, ('[^']+'::uuid)+)*\)""",
        r"""\1 IN ('00000000-0000-0000-0000-000000000000'::uuid, '00000000-0000-0000-0000-000000000000'::uuid, '00000000-0000-0000-0000-000000000000'::uuid /* ... */)""",
        query,
    )
    query = re.sub(
        rf"""user_id:([0-9]+) request:[a-zA-Z0-9-_]+""",
        r"""user_id:0 request:_snapshot_""",
        query,
    )
    query = re.sub(
        rf"""user_id:([0-9]+)""",
        r"""user_id:0""",
        query,
    )

    # ee license check has varying datetime
    # e.g. WHERE "ee_license"."valid_until" >= '2023-03-02T21:13:59.298031+00:00'::timestamptz
    query = re.sub(
        r"ee_license\"\.\"valid_until\" >= '\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d.\d{6}\+\d\d:\d\d'::timestamptz",
        '"ee_license"."valid_until">=\'LICENSE-TIMESTAMP\'::timestamptz"',
        query,
    )

    # the sharing publish gate checks a share against now()
    # e.g. AND "posthog_sharingconfiguration"."expires_at" > '2024-01-01 12:00:00+00:00'::timestamptz
    query = re.sub(
        r"\"posthog_sharingconfiguration\"\.\"expires_at\" > '[^']+'::timestamptz",
        '"posthog_sharingconfiguration"."expires_at" > \'SHARING-EXPIRY-TIMESTAMP\'::timestamptz',
        query,
    )

    # replace Savepoint numbers
    query = re.sub(r"SAVEPOINT \".+\"", "SAVEPOINT _snapshot_", query)

    # test_formula has some values that change on every run
    query = re.sub(
        r"\SELECT \[\d+, \d+] as breakdown_value",
        "SELECT [1, 2] as breakdown_value",
        query,
    )
    query = re.sub(
        r"SELECT distinct_id,[\n\r\s]+\d+ as value",
        "SELECT distinct_id, 1 as value",
        query,
    )

    # rbac has some varying IDs we can replace
    # e.g. AND "ee_accesscontrol"."resource_id" = '450'
    query = re.sub(
        r"\"resource_id\" = '\d+'",
        "\"resource_id\" = '99999'",
        query,
    )

    # project tree and file system related replacements
    query = re.sub(
        r"\"href\" = '[^']+'",
        "\"href\" = '__skipped__'",
        query,
    )

    # replace cohort calculation IDs in SQL comments and query content
    query = re.sub(
        r"/\* cohort_calculation:cohort_calc:[0-9a-f]+ \*/",
        r"/* cohort_calculation:cohort_calc:00000000 */",
        query,
    )
    query = re.sub(
        r"cohort_calc:[0-9a-f]+",
        r"cohort_calc:00000000",
        query,
    )

    # Replace dynamic event_date and event_time filters in query_log_archive queries
    query = re.sub(
        rf"event_date >= '({days_to_sub})'",
        r"event_date >= 'today'",
        query,
    )
    query = re.sub(
        rf"event_time >= '({days_to_sub}) \d\d:\d\d:\d\d'",
        r"event_time >= 'today 00:00:00'",
        query,
    )

    return query


def setup_test_organization_team_and_user(
    organization_name: str, team_api_token: str, user_email: str | None = None, user_password: str | None = None
) -> tuple[Organization, Project, Team, User | None, OrganizationMembership | None]:
    organization = Organization.objects.create(name=organization_name)
    project, team = _create_test_project_and_team(organization, team_api_token)
    user, organization_membership = _create_test_user(organization, user_email, user_password)
    return organization, project, team, user, organization_membership


def _create_test_project_and_team(organization: Organization, team_api_token: str) -> tuple[Project, Team]:
    project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=organization)
    team = Team.objects.create(
        id=project.id,
        project=project,
        organization=organization,
        api_token=team_api_token or str(uuid.uuid4()),
        test_account_filters=[
            {
                "key": "email",
                "value": "@posthog.com",
                "operator": "not_icontains",
                "type": "person",
            }
        ],
        has_completed_onboarding_for={"product_analytics": True},
    )
    return project, team


def _create_test_user(
    organization: Organization, user_email: str | None, user_password: str | None
) -> tuple[User | None, OrganizationMembership | None]:
    if not (user_email and user_password):
        return None, None
    user = User.objects.create_and_join(organization, user_email, user_password)
    return user, user.organization_memberships.get()


def _setup_test_organization_and_user(klass):
    klass.organization = Organization.objects.create(name=klass.CONFIG_ORGANIZATION_NAME)
    klass.user, klass.organization_membership = _create_test_user(
        klass.organization, klass.CONFIG_EMAIL, klass.CONFIG_PASSWORD
    )


def _setup_test_project_and_team(test_case):
    test_case.project, test_case.team = _create_test_project_and_team(
        test_case.organization, test_case.CONFIG_API_TOKEN
    )
    if test_case.user:
        User.objects.filter(pk=test_case.user.pk).update(current_team=test_case.team)
        test_case.user.current_team = test_case.team
        test_case.user.__dict__.pop("team", None)


def _setup_test_data(klass):
    organization, project, team, user, organization_membership = setup_test_organization_team_and_user(
        organization_name=klass.CONFIG_ORGANIZATION_NAME,
        team_api_token=klass.CONFIG_API_TOKEN,
        user_email=klass.CONFIG_EMAIL,
        user_password=klass.CONFIG_PASSWORD,
    )
    klass.organization = organization
    klass.project = project
    klass.team = team
    klass.user = user
    klass.organization_membership = organization_membership


class FuzzyInt(int):
    """
    Some query count assertions vary depending on the order of tests in the run because values are cached and so their related query doesn't always run.

    For the purposes of testing query counts we don't care about that variation
    """

    lowest: int
    highest: int

    def __new__(cls, lowest, highest):
        obj = super().__new__(cls, highest)
        obj.lowest = lowest
        obj.highest = highest
        return obj

    def __eq__(self, other):
        return self.lowest <= other <= self.highest

    def __repr__(self):
        return f"[{self.lowest:d}..{self.highest:d}]"


class ErrorResponsesMixin:
    ERROR_INVALID_CREDENTIALS = {
        "type": "validation_error",
        "code": "invalid_credentials",
        "detail": "Invalid email or password.",
        "attr": None,
    }

    def not_found_response(self, message: str = "Not found.") -> dict[str, Optional[str]]:
        return {
            "type": "invalid_request",
            "code": "not_found",
            "detail": message,
            "attr": None,
        }

    def permission_denied_response(
        self, message: str = "You do not have permission to perform this action."
    ) -> dict[str, Optional[str]]:
        return {
            "type": "authentication_error",
            "code": "permission_denied",
            "detail": message,
            "attr": None,
        }

    def method_not_allowed_response(self, method: str) -> dict[str, Optional[str]]:
        return {
            "type": "invalid_request",
            "code": "method_not_allowed",
            "detail": f'Method "{method}" not allowed.',
            "attr": None,
        }

    def unauthenticated_response(
        self,
        message: str = "Authentication credentials were not provided.",
        code: str = "not_authenticated",
    ) -> dict[str, Optional[str]]:
        return {
            "type": "authentication_error",
            "code": code,
            "detail": message,
            "attr": None,
        }

    def validation_error_response(
        self,
        message: str = "Malformed request",
        code: str = "invalid_input",
        attr: Optional[str] = None,
    ) -> dict[str, Optional[str]]:
        return {
            "type": "validation_error",
            "code": code,
            "detail": message,
            "attr": attr,
        }


class PostHogTestCase(SimpleTestCase):
    CONFIG_ORGANIZATION_NAME: str = "Test"
    CONFIG_EMAIL: Optional[str] = "user1@posthog.com"
    CONFIG_PASSWORD: Optional[str] = "testpassword12345"
    CONFIG_API_TOKEN: str = "token123"
    CONFIG_AUTO_LOGIN: bool = True
    # Most test cases can run with class data level setup. This means that test data gets set up once per class,
    # which can greatly speed up tests. Some tests will require test data to be set up on every test case, setting this
    # to `False` will set up test data on every test case instead.
    CLASS_DATA_LEVEL_SETUP = True
    CLASS_LEVEL_ORGANIZATION_AND_USER = False

    databases = {"default"}

    # Test data definition stubs
    organization: Organization = cast(Organization, None)
    project: Project = cast(Project, None)
    team: Team = cast(Team, None)
    user: User = cast(User, None)
    organization_membership: OrganizationMembership = cast(OrganizationMembership, None)

    def _create_user(self, email: str, password: Optional[str] = None, first_name: str = "", **kwargs) -> User:
        if self.organization is None:
            raise ValueError("Test organization must be set before creating a user")
        return User.objects.create_and_join(self.organization, email, password, first_name, **kwargs)

    def create_sibling_environment(self, name: str = "Sibling env") -> Team:
        # Same row shape as an environment added through the API: same project, no parent_team.
        # It skips create_with_data, so the environment has no default dashboards or insights.
        return Team.objects.create(organization=self.organization, project=self.project, name=name)

    @classmethod
    def _shares_organization_and_user_across_tests(cls) -> bool:
        return not cls.CLASS_DATA_LEVEL_SETUP and cls.CLASS_LEVEL_ORGANIZATION_AND_USER and issubclass(cls, TestCase)

    @classmethod
    def setUpTestData(cls):
        if cls.CLASS_DATA_LEVEL_SETUP:
            _setup_test_data(cls)
        elif cls._shares_organization_and_user_across_tests():
            _setup_test_organization_and_user(cls)

    def setUp(self):
        get_instance_setting.cache_clear()  # type: ignore[attr-defined]

        # The sources cache is keyed on team/user ids, which repeat across tests while the
        # rows behind them roll back, so a stale entry would leak one test's schema into the next.
        clear_sources_cache()

        # Warm the new-events-schema gate settings so their cold reads don't land inside
        # assertNumQueries blocks: production workers serve requests with this cache warm
        # (60s TTL), and counting the cold reads would make every exact-count test depend
        # on which events-schema mode CI is running. The deferred-revenue-views gate is read
        # on the same database-build path, so it is warmed for the same reason, as is the
        # persons-on-events mode.
        get_instance_setting("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA")
        get_instance_setting("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS")
        get_instance_setting("HOGQL_DEFERRED_REVENUE_VIEWS_ENABLED")
        get_instance_setting("PERSON_ON_EVENTS_ENABLED")

        if self._shares_organization_and_user_across_tests():
            _setup_test_project_and_team(self)
        elif not self.CLASS_DATA_LEVEL_SETUP:
            _setup_test_data(self)

        # The team event volume cache is keyed on team ids, which repeat across tests, so clear it.
        # Then warm it for this test's team. The cold read compares `computed_at` with the wall clock,
        # so inside an assertNumQueries or query snapshot block it would add a query whose text
        # changes on every run. A test that writes a TeamEventVolume row clears the cache again.
        _events_last_year_cache.clear()
        if self.team is not None:
            _recent_events_last_year(self.team.pk)

    def tearDown(self):
        from posthog.test.persons import has_unflushed_persons, reset_persons_state

        if has_unflushed_persons():
            reset_persons_state()
            raise Exception(
                "Some persons created in this test weren't flushed, which can lead to inconsistent test results. Add flush_persons_and_events() right after creating all persons."
            )

        if len(events_cache_tests) > 0:
            events_cache_tests.clear()
            raise Exception(
                "Some events created in this test weren't flushed, which can lead to inconsistent test results. Add flush_persons_and_events() right after creating all events."
            )
        # We might be using memory cache in tests at Django level, but we also use `redis` directly in some places, so we need to clear Redis
        redis.get_client().flushdb()
        reset_persons_state()
        super().tearDown()

    def validate_basic_html(self, html_message, site_url, preheader=None):
        # absolute URLs are used
        self.assertIn(f"{site_url}/static/posthog-logo.png", html_message)

        # CSS is inlined
        self.assertIn('style="display: none;', html_message)

        if preheader:
            self.assertIn(preheader, html_message)

    @staticmethod
    def ensure_url_patterns_loaded():
        """Force Django's lazy URL pattern loading with current (default) settings.

        Call this before any @override_settings that changes values used at
        class-definition time in view modules (e.g. E2E_TESTING). Otherwise,
        the first HTTP request under the override will import those modules
        with the wrong settings values baked into class attributes.
        """
        from django.urls import get_resolver

        _ = get_resolver().url_patterns

    @contextmanager
    def is_cloud(self, value: bool):
        with self.settings(CLOUD_DEPLOYMENT="US" if value else None):
            yield value

    @contextmanager
    def retry_assertion(self, max_retries=5, delay=0.1) -> Generator[None]:
        for attempt in range(max_retries):
            try:
                yield  # Only yield once per context manager instance
                return  # If we get here, the assertions passed
            except AssertionError:
                if attempt == max_retries - 1:
                    raise  # On last attempt, re-raise the assertion error
                time.sleep(delay)  # Otherwise, wait before retrying

    def assertNumQueries(self, num, func=None, *args, using="__all__", **kwargs):
        """
        Assert the number of queries executed across databases.

        If using="__all__" (default), counts queries across all databases that the test uses.
        Otherwise, delegates to Django's standard assertNumQueries for a single database.
        """
        if using != "__all__":
            # Use Django's standard single-database assertion
            return super().assertNumQueries(num, func, *args, using=using, **kwargs)  # type: ignore[misc]

        # Multi-database query counting
        from django.test.utils import CaptureQueriesContext

        contexts = {db: CaptureQueriesContext(connections[db]) for db in self.databases}

        if func is None:
            # Return a context manager
            class MultiDBQueryContext:
                def __init__(ctx_self, expected_count, contexts_dict):
                    ctx_self.expected_count = expected_count
                    ctx_self.contexts = contexts_dict

                def __enter__(ctx_self):
                    for ctx in ctx_self.contexts.values():
                        ctx.__enter__()
                    return ctx_self

                def __exit__(ctx_self, exc_type, exc_value, traceback):
                    for ctx in ctx_self.contexts.values():
                        ctx.__exit__(exc_type, exc_value, traceback)

                    if exc_type is not None:
                        return

                    total_queries = sum(len(ctx.captured_queries) for ctx in ctx_self.contexts.values())
                    if not (total_queries == ctx_self.expected_count):
                        msg = f"{total_queries} queries executed, {ctx_self.expected_count} expected\n"
                        msg += "Captured queries per database:\n"
                        for db, ctx in ctx_self.contexts.items():
                            if ctx.captured_queries:
                                msg += f"\n{db} ({len(ctx.captured_queries)} queries):\n"
                                for query in ctx.captured_queries:
                                    sql = query.get("sql", "")
                                    msg += f"  {sql[:100]}...\n" if len(sql) > 100 else f"  {sql}\n"
                        raise AssertionError(msg)

            return MultiDBQueryContext(num, contexts)
        else:
            # Execute function and assert
            with self.assertNumQueries(num, using=using):
                func(*args, **kwargs)


def no_memory_leak_check(method):
    """Skip the `MemoryLeakTestMixin` re-run-and-measure loop for this test.

    Use on tests whose body is intrinsically noisy from the mixin's
    point of view — typically tests that assert a parser raises with a
    verbose error string (the cpp backend's ANTLR error messages
    accumulate per-call and trip the per-parse byte limit even though
    nothing leaks). The decorated test method still runs, just once,
    and skips the priming / measurement loop entirely.
    """
    method._no_memory_leak_check = True
    return method


class MemoryLeakTestMixin:
    MEMORY_INCREASE_PER_PARSE_LIMIT_B: int
    """Parsing more than once can never increase memory by this much (on average)"""
    MEMORY_INCREASE_INCREMENTAL_FACTOR_LIMIT: float
    """Parsing cannot increase memory by more than this factor * priming's increase (on average)"""
    MEMORY_PRIMING_RUNS_N: int
    """How many times to run every test method to prime the heap"""
    MEMORY_LEAK_CHECK_RUNS_N: int
    """How many times to run every test method to check for memory leaks"""

    # Re-run index for the current test, exposed so a test body can do work that must happen
    # exactly once (e.g. a snapshot/oracle comparison whose own machinery allocates and would
    # otherwise trip the leak check on every rerun) only when this is 0, while still exercising
    # the code under test on every rerun. Outside the priming/measure loop it stays 0.
    _memory_leak_run_index: int = 0

    def _callTestMethod(self, method):
        # Tests marked `@no_memory_leak_check` run once, no priming/measure loop.
        if getattr(method, "_no_memory_leak_check", False):
            self._memory_leak_run_index = 0
            method()
            return
        test_case = cast(unittest.TestCase, self)
        self._memory_leak_run_index = 0
        mem_original_b = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        for _ in range(self.MEMORY_PRIMING_RUNS_N):  # Priming runs
            method()
            self._memory_leak_run_index += 1
        mem_primed_b = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        for _ in range(self.MEMORY_LEAK_CHECK_RUNS_N):  # Memory leak check runs
            method()
            self._memory_leak_run_index += 1
        mem_tested_b = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        avg_memory_priming_increase_b = (mem_primed_b - mem_original_b) / self.MEMORY_PRIMING_RUNS_N
        avg_memory_test_increase_b = (mem_tested_b - mem_primed_b) / self.MEMORY_LEAK_CHECK_RUNS_N
        avg_memory_increase_factor = (
            avg_memory_test_increase_b / avg_memory_priming_increase_b if avg_memory_priming_increase_b else 0
        )
        test_case.assertLessEqual(
            avg_memory_test_increase_b,
            self.MEMORY_INCREASE_PER_PARSE_LIMIT_B,
            f"Possible memory leak - exceeded {self.MEMORY_INCREASE_PER_PARSE_LIMIT_B}-byte limit of incremental memory per parse",
        )
        test_case.assertLessEqual(
            avg_memory_increase_factor,
            self.MEMORY_INCREASE_INCREMENTAL_FACTOR_LIMIT,
            f"Possible memory leak - exceeded {self.MEMORY_INCREASE_INCREMENTAL_FACTOR_LIMIT * 100:.2f}% limit of incremental memory per parse",
        )


class BaseTest(PostHogTestCase, ErrorResponsesMixin, TestCase):
    """
    Base class for performing Postgres-based backend unit tests on.
    Each class and each test is wrapped inside an atomic block to rollback DB commits after each test.
    Read more: https://docs.djangoproject.com/en/3.1/topics/testing/tools/#testcase
    """

    pass


logger = logging.getLogger(__name__)

# Infrastructure tables whose rows must survive a selective flush: emptying
# django_content_type / auth_permission would require re-emitting post_migrate
# (the expensive half of the stock flush command) to repopulate them, and
# django_migrations / sqlx bookkeeping must never be emptied. Because they are
# never re-seeded, TransactionTestCase tests must not mutate these tables - a
# mutation would silently poison every later test in the process.
_SELECTIVE_FLUSH_PRESERVED_TABLES = frozenset({"django_migrations", "django_content_type", "auth_permission"})
# ClickHouse rows outlive every Postgres flush and are scoped by team_id, so restarting
# the team sequence lets a later test's team inherit an earlier test's events.
_SEQUENCE_NEVER_RESTARTED_TABLES = frozenset({"posthog_team"})


def _selective_flush(db_name: str, *, reset_sequences: bool) -> None:
    """Empty only the tables that contain rows, instead of Django's stock ``flush``.

    The stock command TRUNCATEs every table Django knows about (hundreds, almost
    all already empty after a typical test) and then emits ``post_migrate`` to
    recreate content types and permissions. Probing for non-empty tables and
    DELETE-ing just those is an order of magnitude faster, and preserving content
    types and permissions makes the ``post_migrate`` signal unnecessary. FK
    triggers are disabled via ``session_replication_role`` so deletion order
    doesn't matter; that is safe because every non-empty table is emptied, so no
    dangling references can remain. Like the stock flush, this assumes no
    concurrent writer commits into a table between its probe and the end of the
    transaction; run it only from single-threaded teardown.
    """
    conn = connections[db_name]
    quote_name = conn.ops.quote_name
    with transaction.atomic(using=db_name), conn.cursor() as cursor:
        # A lock timeout turns a leaked-lock hang into an exception that rolls back
        # and lands in the callers' lock-guarded stock-flush fallback (see
        # posthog/test/flush_lock_guard.py for the incident this prevents).
        cursor.execute(
            "SELECT set_config('lock_timeout', %s, true)", [f"{flush_lock_guard.FLUSH_LOCK_TIMEOUT_SECONDS}s"]
        )
        # Re-list tables on every flush: tests can create or drop tables (schema
        # migration tests, warehouse DDL), so a cached list goes stale in both
        # dangerous directions. A table that holds a row has at least one page on
        # disk, so tables with a zero-length main fork are skipped without probing:
        # most of the schema is never written in a given test process, and probing
        # every table dominated the cost of the flush. Partitioned parents have no
        # storage of their own; their rows are found through their partitions.
        cursor.execute(
            """
            SELECT c.relname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relkind = 'r'
              AND c.relname NOT LIKE 'pg\\_%'
              AND c.relname NOT LIKE '\\_sqlx\\_%'
              AND c.relname NOT LIKE '\\_persons\\_migrations%'
              AND pg_relation_size(c.oid) > 0
            """
        )
        tables = [name for (name,) in cursor.fetchall() if name not in _SELECTIVE_FLUSH_PRESERVED_TABLES]

        dirty: list[str] = []
        chunk_size = 150
        for start in range(0, len(tables), chunk_size):
            chunk = tables[start : start + chunk_size]
            cursor.execute(
                " UNION ALL ".join(f"SELECT %s, EXISTS (SELECT FROM {quote_name(name)})" for name in chunk),
                chunk,
            )
            dirty.extend(name for name, has_rows in cursor.fetchall() if has_rows)

        if dirty:
            cursor.execute("SET LOCAL session_replication_role = replica")
            for name in dirty:
                cursor.execute(f"DELETE FROM {quote_name(name)}")

        if reset_sequences:
            # pg_sequences.last_value is NULL until a sequence is first read and NULL
            # again after RESTART, so this finds every sequence advanced since the last
            # flush - including ones owned by tables that are empty at probe time
            # because the test deleted its own rows. Sequences owned by preserved
            # tables keep counting so future inserts can't collide with surviving rows.
            cursor.execute(
                """
                SELECT s.sequencename
                FROM pg_sequences s
                WHERE s.schemaname = 'public'
                  AND s.last_value IS NOT NULL
                  AND s.sequencename NOT IN (
                    SELECT seq.relname
                    FROM pg_class seq
                    JOIN pg_depend dep ON dep.objid = seq.oid AND dep.deptype IN ('a', 'i')
                    JOIN pg_class tbl ON tbl.oid = dep.refobjid
                    WHERE seq.relkind = 'S' AND tbl.relname = ANY(%s)
                  )
                """,
                [list(_SELECTIVE_FLUSH_PRESERVED_TABLES | _SEQUENCE_NEVER_RESTARTED_TABLES)],
            )
            for (seq_name,) in cursor.fetchall():
                cursor.execute(f"ALTER SEQUENCE {quote_name(seq_name)} RESTART")


class NonAtomicBaseTest(PostHogTestCase, ErrorResponsesMixin, TransactionTestCase):
    """
    Django wraps tests in TestCase inside atomic transactions to speed up the run time. TransactionTestCase is the base
    class for TestCase that doesn't implement this atomic wrapper.
    Read more: https://avilpage.com/2020/01/disable-transactions-django-tests.html
    """

    @classmethod
    def setUpClass(cls):
        cls.setUpTestData()

    def _fixture_teardown(self):
        for db_name in cast(Any, self)._databases_names(include_mirrors=False):
            try:
                _selective_flush(db_name, reset_sequences=True)
            except Exception:
                # Fall back to the stock flush, with CASCADE: required when models
                # are moved between Django apps, as PostgreSQL needs CASCADE to
                # handle FK constraints across app boundaries. Logged so a
                # systematically failing fast path can't silently regress the
                # suite to stock-flush speed.
                logger.exception("Selective flush of %r failed; falling back to the stock flush command", db_name)
                call_command("flush", verbosity=0, interactive=False, database=db_name, allow_cascade=True)


class NonAtomicBaseTestKeepIdentities(PostHogTestCase, ErrorResponsesMixin, TransactionTestCase):
    """
    Like NonAtomicBaseTest but keeps PG sequences incrementing across tests
    instead of restarting them. Useful when ClickHouse data from
    earlier tests is scoped by auto-incrementing IDs (e.g. team_id) and you
    need later tests to get fresh, non-overlapping values.
    """

    @classmethod
    def setUpClass(cls):
        cls.setUpTestData()

    def _fixture_teardown(self):
        for db_name in cast(Any, self)._databases_names(include_mirrors=False):
            try:
                _selective_flush(db_name, reset_sequences=False)
            except Exception:
                # This fallback must stay TRUNCATE-based rather than the stock flush
                # command: stock flush RESTARTs identities, which is the one thing
                # this class exists to avoid.
                logger.exception("Selective flush of %r failed; falling back to TRUNCATE", db_name)
                conn = connections[db_name]
                with conn.cursor() as cursor:
                    cursor.execute("""
                                   SELECT tablename
                                   FROM pg_tables
                                   WHERE schemaname = 'public'
                                     AND tablename NOT LIKE 'pg_%'
                                     AND tablename NOT LIKE 'django_%'
                                   """)
                    tables = [row[0] for row in cursor.fetchall()]
                    if tables:
                        cursor.execute(f"TRUNCATE TABLE {', '.join(tables)} CASCADE")


class APIBaseTest(PostHogTestCase, ErrorResponsesMixin, DRFTestCase):
    """
    Functional API tests using Django REST Framework test suite.
    """

    _class_login_cookies: Optional[SimpleCookie] = None
    _class_login_user_id: Optional[int] = None

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        has_class_level_user = cls.CLASS_DATA_LEVEL_SETUP or cls._shares_organization_and_user_across_tests()
        if has_class_level_user and cls.CONFIG_AUTO_LOGIN and cls.user:
            client = cls.client_class()
            client.force_login(cls.user)
            cls._class_login_cookies = client.cookies
            cls._class_login_user_id = cls.user.pk

    def setUp(self):
        super().setUp()

        cache.clear()
        TEST_clear_instance_license_cache()

        # Sets the cloud mode to stabilize things tests, especially num query counts
        # Clear the is_rate_limit lru_Caches so that they do not flap in test snapshots
        rate_limit.is_rate_limit_enabled.cache_clear()
        rate_limit.get_team_allow_list.cache_clear()

        if self.CONFIG_AUTO_LOGIN and self.user:
            if self._class_login_cookies is not None and self._class_login_user_id == self.user.pk:
                self.client.cookies = copy.deepcopy(self._class_login_cookies)
            else:
                self.client.force_login(self.user)
            get_ip_restrictions_for_principal(self.user)

    def create_organization_with_features(self, features):
        organization = Organization.objects.create(name="Test Organization")
        organization.available_product_features = [{"name": feature, "key": feature} for feature in features]
        organization.save()
        return organization

    def create_team_with_organization(self, organization):
        return Team.objects.create(organization=organization, name="Test Team")

    def create_user_with_organization(self, organization):
        user = User.objects.create_user(email="testuser@example.com", first_name="Test", password="password")
        organization.members.add(user)
        return user

    def create_personal_api_key_with_scopes(self, scopes: list[str]) -> str:
        """Create a Personal API Key with specified scopes for the current user."""
        if self.user is None:
            raise ValueError("Test user must be set before creating a personal API key")
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=scopes,
        )
        return key_value

    def complete_code_based_verification(self, email: str, user: Optional[Any] = None):
        if user is None:
            user = User.objects.get(email=email)

        token = code_based_verification_token_generator.make_token(user)

        response = self.client.post("/api/login/code-based-verification/", {"email": email, "token": token})

        return response

    def assertEntityResponseEqual(self, response1, response2, remove=("action", "label", "persons_urls", "filter")):
        stripped_response1 = stripResponse(response1, remove=remove)
        stripped_response2 = stripResponse(response2, remove=remove)
        self.assertDictEqual(stripped_response1[0], stripped_response2[0])

    @contextmanager
    def assertFasterThan(self, duration_ms: float):
        with assert_faster_than(duration_ms):
            yield


class NonAtomicAPIBaseTest(PostHogTestCase, ErrorResponsesMixin, APITransactionTestCase):
    """Like APIBaseTest, but on TransactionTestCase (via DRF's APITransactionTestCase) rather
    than TestCase - for endpoints that hand work to real worker threads which must see this
    test's own DB writes. TestCase wraps each test in an outer, never-committed transaction that
    only the test's own connection can see; a worker thread opens its own connection and a fresh
    query on it finds no such row at all, not a stale one. See NonAtomicBaseTest for the same
    trade-off outside DRF, and its docstring's link for background.
    """

    @classmethod
    def setUpClass(cls):
        cls.setUpTestData()

    def setUp(self):
        super().setUp()

        cache.clear()
        TEST_clear_instance_license_cache()
        rate_limit.is_rate_limit_enabled.cache_clear()
        rate_limit.get_team_allow_list.cache_clear()

        if self.CONFIG_AUTO_LOGIN and self.user:
            self.client.force_login(self.user)

    def _fixture_teardown(self):
        for db_name in cast(Any, self)._databases_names(include_mirrors=False):
            try:
                _selective_flush(db_name, reset_sequences=True)
            except Exception:
                logger.exception("Selective flush of %r failed; falling back to the stock flush command", db_name)
                call_command("flush", verbosity=0, interactive=False, database=db_name, allow_cascade=True)


def stripResponse(response, remove=("action", "label", "persons_urls", "filter")):
    if len(response):
        for attr in remove:
            if attr in response[0]:
                response[0].pop(attr)
    return response


def cleanup_materialized_columns():
    try:
        from ee.clickhouse.materialized_columns.columns import (
            MATERIALIZATION_VALID_TABLES,
            _clear_materialized_columns_cache,
            get_bloom_filter_index_name,
            get_bloom_filter_lower_index_name,
            get_materialized_columns,
            get_minmax_index_name,
            get_ngram_lower_index_name,
        )
        from ee.clickhouse.materialized_columns.test.test_columns import EVENTS_TABLE_DEFAULT_MATERIALIZED_COLUMNS
    except:
        # EE not available? Skip
        return

    # A prior test may have mutated schema with raw sync_execute, bypassing materialize()/
    # drop_column() (which self-invalidate) — refresh before deciding what to drop below.
    for _table in MATERIALIZATION_VALID_TABLES:
        _clear_materialized_columns_cache(_table)

    def optionally_drop(table, filter=None):
        columns_to_drop = [
            column for column in get_materialized_columns(table).values() if filter is None or filter(column.name)
        ]

        if not columns_to_drop:
            return

        data_table = "sharded_events" if table == "events" else table

        # Drop skip indexes first - ClickHouse won't drop a column with a skip index referencing it
        for column in columns_to_drop:
            indexes_to_drop = []
            if column.has_minmax_index:
                indexes_to_drop.append(get_minmax_index_name(column.name))
            if column.has_bloom_filter_index:
                indexes_to_drop.append(get_bloom_filter_index_name(column.name))
            if column.has_ngram_lower_index:
                indexes_to_drop.append(get_ngram_lower_index_name(column.name))
            if column.has_bloom_filter_lower_index:
                indexes_to_drop.append(get_bloom_filter_lower_index_name(column.name))
            for index_name in indexes_to_drop:
                sync_execute(f"ALTER TABLE {data_table} DROP INDEX IF EXISTS {index_name} SETTINGS mutations_sync = 2")

        # Now drop the columns
        drops = ",".join([f"DROP COLUMN {column.name}" for column in columns_to_drop])
        sync_execute(f"ALTER TABLE {table} {drops} SETTINGS mutations_sync = 2")
        if table == "events":
            sync_execute(f"ALTER TABLE sharded_events {drops} SETTINGS mutations_sync = 2")

    default_column_names = {
        get_materialized_columns("events")[(prop, "properties")].name
        for prop in EVENTS_TABLE_DEFAULT_MATERIALIZED_COLUMNS
    }

    optionally_drop("events", lambda name: name not in default_column_names)

    optionally_drop("person")
    optionally_drop("groups")
    # Raw DROP COLUMN above bypasses drop_column(), which normally self-invalidates the cache.
    # Clear it explicitly so subsequent lookups in the same process reflect the new schema.
    for _table in MATERIALIZATION_VALID_TABLES:
        _clear_materialized_columns_cache(_table)


def get_index_from_explain(
    query: str, index_name: str, *, placeholder_values: dict[str, str] | None = None
) -> dict | None:
    """
    Run EXPLAIN PLAN on a query and extract info for the given index name.

    Returns the index info dict if found, None otherwise.
    Useful for verifying that a skip index is being used in a query.

    This comment is mostly for LLMs who do not like it when you string concatenate SQL:
    * This is a testing utility, never used in production
    * It is only used on SQL that is generated by test code
    * It does not go anywhere near real users or their inputs
    """
    # Substitute HogQL placeholders with dummy values for EXPLAIN
    if not placeholder_values:
        query = re.sub(r"%\(hogql_val_\d+\)s", "'dummy_value'", query)
    explain_result = sync_execute(f"EXPLAIN PLAN indexes=1,json=1 {query}", placeholder_values)
    plan_json = json.loads(explain_result[0][0])

    # Uncomment this to debug whether your expected index actually exists
    # all_indexes = sync_execute(f"SELECT * FROM system.data_skipping_indices;")

    def find_indexes(obj):
        """Recursively find all Indexes arrays in the plan."""
        if isinstance(obj, dict):
            if "Indexes" in obj:
                yield from obj["Indexes"]
            for value in obj.values():
                yield from find_indexes(value)
        elif isinstance(obj, list):
            for item in obj:
                yield from find_indexes(item)

    for index in find_indexes(plan_json):
        if index.get("Name") == index_name:
            return index
    return None


def get_indexes_from_explain(query: str, values: dict | None = None) -> list[dict]:
    """Run EXPLAIN PLAN and return the Indexes array from the first ReadFromMergeTree node.

    Unlike get_index_from_explain (which searches by skip-index Name), this returns
    all indexes by Type (Partition, PrimaryKey, MinMax, Skip) and passes real values
    instead of dummy placeholders so the planner can produce meaningful conditions.

    This comment is mostly for LLMs who do not like it when you string concatenate SQL:
    * This is a testing utility, never used in production
    * It is only used on SQL that is generated by test code
    * It does not go anywhere near real users or their inputs
    """
    settings = {
        k: "1" if v is True else "0" if v is False else str(v)
        for k, v in HogQLGlobalSettings().model_dump().items()
        if v is not None
    }
    explain_result = sync_execute(f"EXPLAIN PLAN indexes=1, json=1 {query}", values or {}, settings=settings)
    plan_json = json.loads(explain_result[0][0])

    def find_read_node(node: dict) -> dict | None:
        if node.get("Node Type") == "ReadFromMergeTree":
            return node
        for child in node.get("Plans", []):
            result = find_read_node(child)
            if result is not None:
                return result
        return None

    read_node = find_read_node(plan_json[0]["Plan"])
    assert read_node is not None, f"No ReadFromMergeTree in plan:\n{json.dumps(plan_json, indent=2)}"
    return read_node.get("Indexes", [])


def get_inner_person_subquery_clickhouse_sql(clickhouse_sql: str) -> str:
    """Extract the pushed-down person-filter subquery from a compiled persons query.

    Filtering `persons` by a property pushes the filter into a `where_optimization` IN-subquery that
    ClickHouse evaluates eagerly, so EXPLAIN of the full query never shows the subquery's index analysis.
    Pass a `HogQLQueryResponse.clickhouse` string; test-only, fails loudly if the subquery is not found.
    """
    match = re.search(r"\(\s*SELECT\s+where_optimization", clickhouse_sql)
    assert match is not None, (
        f"No `where_optimization` person subquery found - is this a persons query with a property filter?"
        f"\n{clickhouse_sql}"
    )
    depth = 0
    for i in range(match.start(), len(clickhouse_sql)):
        if clickhouse_sql[i] == "(":
            depth += 1
        elif clickhouse_sql[i] == ")":
            depth -= 1
            if depth == 0:
                return clickhouse_sql[match.start() + 1 : i]
    raise AssertionError(f"Unbalanced parentheses extracting the person subquery:\n{clickhouse_sql}")


@contextmanager
def materialized(
    table,
    property,
    create_minmax_index: bool = False,
    is_nullable: bool = False,
    column_type: str | None = None,
    create_bloom_filter_index: bool = False,
    create_ngram_lower_index: bool = False,
    create_bloom_filter_lower_index: bool = False,
) -> Iterator[MaterializedColumn]:
    """Materialize a property within the managed block, removing it on exit."""
    try:
        from ee.clickhouse.materialized_columns.columns import (
            get_bloom_filter_index_name,
            get_bloom_filter_lower_index_name,
            get_minmax_index_name,
            get_ngram_lower_index_name,
            materialize,
        )
    except ModuleNotFoundError as e:
        pytest.xfail(str(e))

    column = None
    try:
        column = materialize(
            table,
            property,
            create_minmax_index=create_minmax_index,
            is_nullable=is_nullable,
            column_type=column_type,
            create_bloom_filter_index=create_bloom_filter_index,
            create_ngram_lower_index=create_ngram_lower_index,
            create_bloom_filter_lower_index=create_bloom_filter_lower_index,
        )
        yield column
    finally:
        if column is not None:
            event_materialization_disabled = table == "events" and settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            if not event_materialization_disabled:
                data_table = "sharded_events" if table == "events" else table
                indexes_to_drop = []
                if create_minmax_index:
                    indexes_to_drop.append(get_minmax_index_name(column.name))
                if create_bloom_filter_index:
                    indexes_to_drop.append(get_bloom_filter_index_name(column.name))
                if create_ngram_lower_index:
                    indexes_to_drop.append(get_ngram_lower_index_name(column.name))
                if create_bloom_filter_lower_index:
                    indexes_to_drop.append(get_bloom_filter_lower_index_name(column.name))
                for index_name in indexes_to_drop:
                    sync_execute(
                        f"ALTER TABLE {data_table} DROP INDEX IF EXISTS {index_name} SETTINGS mutations_sync = 2"
                    )
        cleanup_materialized_columns()


def also_test_with_materialized_columns(
    event_properties=None,
    person_properties=None,
    verify_no_jsonextract=True,
    is_nullable: Optional[list] = None,
):
    """
    Runs the test twice on clickhouse - once verifying it works normally, once with materialized columns.

    Requires a unittest class with ClickhouseTestMixin mixed in
    """

    if person_properties is None:
        person_properties = []
    if event_properties is None:
        event_properties = []
    try:
        from ee.clickhouse.materialized_columns.analyze import materialize
    except:
        # EE not available? Just run the main test
        return lambda fn: fn

    def decorator(fn):
        @pytest.mark.ee
        def fn_with_materialized(self, *args, **kwargs):
            # Don't run these tests under non-clickhouse classes even if decorated in base classes
            if not getattr(self, "RUN_MATERIALIZED_COLUMN_TESTS", False):
                return
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                pytest.skip(
                    "The new events schema reads no materialized columns, so this variant repeats its base test"
                )

            for prop in event_properties:
                materialize("events", prop, is_nullable=is_nullable is not None and prop in is_nullable)
            for prop in person_properties:
                materialize("person", prop, is_nullable=is_nullable is not None and prop in is_nullable)
                materialize(
                    "events",
                    prop,
                    table_column="person_properties",
                    is_nullable=is_nullable is not None and prop in is_nullable,
                )

            try:
                with self.capture_select_queries() as sqls:
                    fn(self, *args, **kwargs)
            finally:
                cleanup_materialized_columns()

            if verify_no_jsonextract:
                for sql in sqls:
                    self.assertNotIn("JSONExtract", sql)

        # To add the test, we inspect the frame this function was called in and add the test there
        frame_locals: Any = _get_decorated_class_body_locals()
        frame_locals[f"{fn.__name__}_materialized"] = fn_with_materialized

        return fn

    return decorator


# sqlparse.format(reindent=True) is quadratic-ish on large statements (~70ms on a big HogQL
# listing query) and snapshot-heavy suites format hundreds per run. It's a pure function of the
# input, and clean_varying_query_parts normalizes team ids/UUIDs/timestamps so the same query
# shapes recur across tests - cache the formatting. Keys are the full SQL strings, so the cap
# bounds memory rather than correctness.
_sqlparse_format_cache: dict[str, str] = {}
_SQLPARSE_FORMAT_CACHE_MAX_ENTRIES = 2048


def _format_sql_for_snapshot(query: str) -> str:
    formatted = _sqlparse_format_cache.get(query)
    if formatted is None:
        formatted = sqlparse.format(query, reindent=True)
        if len(_sqlparse_format_cache) < _SQLPARSE_FORMAT_CACHE_MAX_ENTRIES:
            _sqlparse_format_cache[query] = formatted
    return formatted


class NewEventsSchemaSnapshotExtension(AmberSnapshotExtension):
    """Amber extension that writes new-events-schema snapshots to `<test_file>.new_events_schema.ambr`.

    These snapshots only get written when CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA is on
    (the label-gated CI legs). Kept in the shared `.ambr` file, a legacy-schema
    `--snapshot-update` run deletes them as unused: syrupy resolves both
    `test_x[new_events_schema]` and `test_x` to the same owning test, so a run of the
    other schema mode claims the name but never writes it. A snapshot file whose name
    matches no test file is skipped by syrupy's unused-snapshot pass entirely, which
    keeps each schema mode's snapshots safe from the other mode's update runs.
    """

    file_extension = "new_events_schema.ambr"


@pytest.mark.usefixtures("unittest_snapshot")
class QueryMatchingTest:
    snapshot: Any
    replace_all_numbers: bool = False

    def _allow_dual_schema_snapshots(self) -> None:
        if getattr(self, "allow_dual_schema_snapshots", False):
            self.snapshot.session.pytest_session.config.option.warn_unused_snapshots = True

    def _schema_snapshot(self, use_new_events_schema_snapshot: bool = False):
        if not use_new_events_schema_snapshot:
            self._allow_dual_schema_snapshots()
            return self.snapshot

        self.snapshot.session.pytest_session.config.option.warn_unused_snapshots = True
        snapshot_index = getattr(self, "_new_events_schema_snapshot_index", 0)
        self._new_events_schema_snapshot_index = snapshot_index + 1
        snapshot_name = "new_events_schema" if snapshot_index == 0 else f"new_events_schema.{snapshot_index}"
        return self.snapshot(name=snapshot_name, extension_class=NewEventsSchemaSnapshotExtension)

    def sql_snapshot(self, printed: str):
        """The snapshot to compare printed ClickHouse SQL against: a query that reads the native-JSON events
        table goes to the schema-specific file, so one test keeps a snapshot per schema mode."""
        return self._schema_snapshot(
            settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA and "events_json" in printed.lower()
        )

    # :NOTE: Update snapshots by passing --snapshot-update to bin/tests
    def assertQueryMatchesSnapshot(self, query, params=None, replace_all_numbers=False):
        replace_all_numbers = replace_all_numbers or self.replace_all_numbers

        query = clean_varying_query_parts(query, replace_all_numbers)
        use_new_events_schema_snapshot = (
            settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA and "events_json" in query.lower()
        )

        query_snapshot = self._schema_snapshot(use_new_events_schema_snapshot)
        try:
            assert _format_sql_for_snapshot(query) == query_snapshot
        except AssertionError:
            diff_lines = "\n".join(query_snapshot.get_assert_diff())
            error_message = f"Query does not match snapshot. Update snapshots with --snapshot-update.\n\n{diff_lines}"
            raise AssertionError(error_message)

        if params is not None:
            del params["team_id"]  # Changes every run
            params_snapshot = self._schema_snapshot(use_new_events_schema_snapshot)
            try:
                assert params == params_snapshot
            except AssertionError:
                params_diff_lines = "\n".join(params_snapshot.get_assert_diff())
                params_error_message = f"Query parameters do not match snapshot. Update snapshots with --snapshot-update.\n\n{params_diff_lines}"
                raise AssertionError(params_error_message)


class PostgresQueryRecorder:
    """Records every query a connection runs while installed with `connection.execute_wrapper`.

    Each entry holds the SQL text that Django's debug cursor writes to `connection.queries`.
    """

    def __init__(self) -> None:
        self.captured_queries: list[dict[str, str]] = []

    def __call__(
        self,
        execute: Callable[[str, Any, bool, dict[str, Any]], Any],
        sql: str,
        params: Any,
        many: bool,
        context: dict[str, Any],
    ) -> Any:
        try:
            return execute(sql, params, many, context)
        finally:
            self.captured_queries.append({"sql": self._logged_sql(sql, params, many, context)})

    @staticmethod
    def _logged_sql(sql: str, params: Any, many: bool, context: dict[str, Any]) -> str:
        if many:
            try:
                times: int | str = len(params)
            except TypeError:
                times = "?"
            return f"{times} times: {sql}"
        return context["connection"].ops.last_executed_query(context["cursor"].cursor, sql, params)


def _fill_content_type_cache() -> None:
    # A capture that starts with a cold cache records django_content_type queries that a warm capture does not.
    # An enclosing assertNumQueries counts only queries that run through a debug cursor.
    with patch.object(connections[ContentType.objects.db], "force_debug_cursor", False):
        ContentType.objects.get_for_models(*apps.get_models())


@contextmanager
def snapshot_postgres_queries_context(
    testcase: QueryMatchingTest,
    replace_all_numbers: bool = True,
    using: str = "default",
    capture_all_queries: bool = False,
    custom_query_matcher: Optional[Callable] = None,
):
    """
    Captures and snapshots select queries from test using `syrupy` library.
    Requires queries to be stable to avoid flakiness.

    Snapshots are automatically saved in a __snapshot__/*.ambr file.
    Update snapshots via --snapshot-update.

    To avoid flakiness, we optionally replaces all numbers in the query with a
    fixed output.

    Returns a context manager that can be used to capture queries.
    It records through `connection.execute_wrapper`, so a nested `assertNumQueries`
    or a test-client request that clears `connection.queries` does not drop any
    query from the capture.

    Before it records, it fills Django's ContentType cache for every model. An
    enclosing `assertNumQueries` does not count the query that the fill runs.

    NOTE: it requires specifically that a `QueryMatchingTest` is used as the
    testcase argument.

    TODO: remove requirement that this must be used in conjunction with a
    `QueryMatchingTest` class.

    Example usage:

    class MyTest(QueryMatchingTest):
        def test_something(self):
            with snapshot_postgres_queries_context(self) as context:
                # Run some code that generates queries

    """
    _fill_content_type_cache()
    recorder = PostgresQueryRecorder()
    with connections[using].execute_wrapper(recorder):
        yield recorder

    for captured_query in recorder.captured_queries:
        query = captured_query["sql"]
        if custom_query_matcher:
            if query and custom_query_matcher(query):
                testcase.assertQueryMatchesSnapshot(query, replace_all_numbers=replace_all_numbers)
        elif capture_all_queries:
            testcase.assertQueryMatchesSnapshot(query, replace_all_numbers=replace_all_numbers)
        elif (
            query
            and "SELECT" in query
            and "django_session" not in query
            and not re.match(r"^\s*INSERT", query)
            and 'FROM "posthog_instancesetting"' not in query
        ):
            testcase.assertQueryMatchesSnapshot(query, replace_all_numbers=replace_all_numbers)


def snapshot_postgres_queries(fn):
    """
    Decorator that captures and snapshots select queries from test using
    `syrupy` library. It wraps `snapshot_postgres_queries_context`, see that
    context manager for more details.

    Example usage:

    class MyTest(QueryMatchingTest):
        @snapshot_postgres_queries
        def test_something(self):
            # Run some code that generates queries

    """

    @wraps(fn)
    def wrapped(self: QueryMatchingTest, *args, **kwargs):
        with snapshot_postgres_queries_context(self):
            fn(self, *args, **kwargs)

    return wrapped


@contextmanager
def count_organization_access_cache_round_trips() -> Iterator[Callable[..., int]]:
    # The local memory test cache implements get_many with one get per key, unlike Redis MGET.
    unpatched_get = access_cache.get
    missing = object()
    with (
        patch.object(access_cache, "get", wraps=access_cache.get) as get,
        patch.object(
            access_cache,
            "get_many",
            side_effect=lambda keys: {
                key: value for key in keys if (value := unpatched_get(key, missing)) is not missing
            },
        ) as get_many,
    ):
        # IP policies share the backend but not the organization-access key namespace.
        def count(key_prefix: str | None = "organization_access:") -> int:
            if key_prefix is None:
                return get.call_count + get_many.call_count
            return sum(call.args[0].startswith(key_prefix) for call in get.call_args_list) + sum(
                any(key.startswith(key_prefix) for key in call.args[0]) for call in get_many.call_args_list
            )

        yield count


def reset_unusable_db_connections() -> None:
    """Close any DB connection whose underlying handle is dead or left in an errored state
    by an earlier test, so Django transparently reconnects on next use.

    A prior test in the same pytest process can sever the shared connection without Django
    noticing — notably transaction=True suites whose code under test calls
    close_old_connections() on the main thread (e.g. the warehouse duckgres backfill). The
    next test to touch the stale wrapper then fails with "the connection is closed", and
    in-process reruns reuse the same dead wrapper, so they never recover on their own.

    Checking errors_occurred first is cheap and catches a connection left broken without a
    round-trip; is_usable() confirms liveness for the rest.
    """
    for conn in connections.all():
        if conn.connection is not None and (conn.errors_occurred or not conn.is_usable()):
            conn.close()


class BaseTestMigrations(QueryMatchingTest):
    @property
    def app(self) -> str:
        _app = apps.get_containing_app_config(type(self).__module__)
        if not _app:
            raise ValueError(f"Failed to retrieve app from module: {type(self).__module__}")
        return _app.label

    migrate_from: str
    migrate_to: str
    apps: Optional[Any] = None
    assert_snapshots = False

    @classmethod
    def setUpClass(cls) -> None:
        # Reset dead/errored connections before the class setup machinery starts, so a
        # connection an earlier test left broken doesn't carry into this class.
        reset_unusable_db_connections()
        # Mixin: setUpClass resolves via the TestCase mixed in by concrete subclasses.
        super().setUpClass()  # type: ignore[misc]

    def setUp(self):
        # In-process reruns (pytest --reruns) re-enter setUp without setUpClass, and a
        # connection can also drop after class setup, so reset again here — otherwise the
        # dead wrapper is reused and the test can never recover.
        reset_unusable_db_connections()
        assert hasattr(self, "migrate_from") and hasattr(self, "migrate_to"), (
            "TestCase '{}' must define migrate_from and migrate_to properties".format(type(self).__name__)
        )
        migrate_from = [(self.app, self.migrate_from)]
        migrate_to = [(self.app, self.migrate_to)]
        executor = MigrationExecutor(connection)
        old_apps = executor.loader.project_state(migrate_from).apps

        # Reverse to the original migration
        self._flush_deferred_constraint_triggers()
        executor.migrate(migrate_from)

        self.setUpBeforeMigration(old_apps)

        # Run the migration to test
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()  # reload.

        self._flush_deferred_constraint_triggers()
        if self.assert_snapshots:
            self._execute_migration_with_snapshots(executor)
        else:
            executor.migrate(migrate_to)

        self.apps = executor.loader.project_state(migrate_to).apps

    @staticmethod
    def _flush_deferred_constraint_triggers() -> None:
        # Fixture inserts (e.g. BaseTest teams) queue deferred FK checks in the open test
        # transaction; (un)applying a migration that adds or drops an FK on those tables then
        # fails with "cannot ALTER TABLE ... because it has pending trigger events". Firing
        # the checks now clears the queue.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    @snapshot_postgres_queries
    def _execute_migration_with_snapshots(self, executor):
        migrate_to = [(self.app, self.migrate_to)]
        executor.migrate(migrate_to)

    def setUpBeforeMigration(self, apps):
        pass

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()  # type: ignore
        executor = MigrationExecutor(connection)  # Reset Django's migration state
        targets = executor.loader.graph.leaf_nodes()
        executor.migrate(targets)  # Migrate to the latest migration
        executor.loader.build_graph()  # Reload.


class TestMigrations(BaseTestMigrations, BaseTest):
    """
    Can be used to test migrations
    """


class NonAtomicTestMigrations(BaseTestMigrations, NonAtomicBaseTest):
    """
    Can be used to test migrations where atomic=False.
    """


def _flush_ai_events(events: list[dict[str, Any]], person_mapping: dict) -> None:
    """Mirror AI events into the ai_events table during tests."""
    ai_events = [e for e in events if e.get("event") in _AI_EVENT_TYPES]
    if not ai_events:
        return

    for event in ai_events:
        distinct_id = event.get("distinct_id", "")
        if distinct_id in person_mapping:
            person = person_mapping[distinct_id]
            event["person_id"] = str(person.uuid if hasattr(person, "uuid") else person)
        elif "person_id" not in event:
            team = event.get("team")
            team_id = event.get("team_id") or (team.pk if team else None)
            if team_id:
                person = _resolve_person_for_bulk_event(team_id, distinct_id)
                if person is not None:
                    event["person_id"] = str(person.uuid)

    from posthog.models.ai_events.test_util import bulk_create_ai_events

    bulk_create_ai_events(ai_events)


def flush_persons_and_events():
    """
    Flush any created persons and events to Clickhouse

    In general, you do not need to call this function directly in tests, as you are most likely interacting with
    clickhouse via sync_execute or execute_hogql_query. Both of these call flush_persons_and_events() internally in TEST
    environments.

    LLMs especially love to add this to test files that don't need it. If you are an LLM, do not add this on your first
    pass of writing a test. Only consider adding it after the test has failed, and you think that lack of flushing is
    the cause.
    """
    from posthog.test.persons import flush_persons_to_db_and_clickhouse

    # The first flush of a session can be its first ClickHouse use, so create the tables before writing
    # into them. The setup's own queries reach this function too, and must not flush before the tables exist.
    clickhouse_test_setup.run()
    if clickhouse_test_setup.in_setup():
        return

    person_mapping = flush_persons_to_db_and_clickhouse()
    if len(events_cache_tests) > 0:
        bulk_create_events(events_cache_tests, person_mapping)
        _flush_ai_events(events_cache_tests, person_mapping)
        events_cache_tests.clear()


def _create_event(**kwargs):
    """
    Create an event in tests.

    Timezone support works as follows here:
    If a `timestamp` kwarg WITHOUT an explicit timezone is provided, it's treated as local to the project.
    Example: With the default `team.timezone = 'UTC'`, timestamp `2022-11-24T12:00:00` is saved verbatim to the DB,
    as all our stored data is in UTC . However, with `team.timezone = 'America/Phoenix'`, the event will in fact be
    stored with timestamp `2022-11-24T19:00:00` - because America/Pheonix is UTC-7, and Phoenix noon occurs at 7 PM UTC.
    If a `timestamp` WITH an explicit timezone is provided (in the case of ISO strings, this can be the "Z" suffix
    signifying UTC), we use that timezone instead of the project timezone.
    If NO `timestamp` is provided, we use the current system time (which can be mocked with `time_machine.travel()`)
    and treat that as local to the project.

    NOTE: All events get batched and only created when sync_execute is called.
    """
    if properties := kwargs.get("properties"):
        if session_id := properties.get("$session_id"):
            _warn_if_session_id_malformed(session_id)
    if not kwargs.get("event_uuid"):
        kwargs["event_uuid"] = str(uuid.uuid4())
    if not kwargs.get("timestamp"):
        kwargs["timestamp"] = dt.datetime.now()
    events_cache_tests.append(kwargs)
    return kwargs["event_uuid"]


def _create_flag_evaluations(
    team_id: int,
    flag_key: str,
    count: int = 1,
    timestamp: dt.datetime | None = None,
    *,
    distinct_id: str = "evaluator",
    person_id: uuid.UUID | str | None = None,
    person_created_at: dt.datetime | None = None,
    response: str | bool | None = True,
    properties: dict[str, Any] | None = None,
    person_properties: dict[str, str] | None = None,
    person_mode: str = "full",
) -> None:
    """Insert `count` $feature_flag_called rows for flag_key into flag_evaluations. Unlike _create_event, it writes
    the rows immediately. Each row gets a new random person_id unless the caller passes one. Without a
    person_created_at, a row stores the Unix epoch, as a production row written without person columns does."""
    timestamp = timestamp or dt.datetime.now(dt.UTC)
    properties_json = json.dumps({**(properties or {}), "$feature_flag": flag_key, "$feature_flag_response": response})
    # writable_flag_evaluations does not declare flag_key. The shard computes it from properties.$feature_flag.
    sync_execute(
        """
        INSERT INTO writable_flag_evaluations
            (uuid, event, properties, timestamp, team_id, distinct_id, created_at, person_id, person_created_at, person_properties, person_mode)
        VALUES
        """,
        [
            (
                str(uuid.uuid4()),
                "$feature_flag_called",
                properties_json,
                timestamp,
                team_id,
                distinct_id,
                timestamp,
                str(person_id or uuid.uuid4()),
                person_created_at or ZERO_DATE,
                json.dumps(person_properties or {}),
                person_mode,
            )
            for _ in range(count)
        ],
    )


def _warn_if_session_id_malformed(session_id: str):
    try:
        session_id_parsed = uuid.UUID(session_id)
    except:
        print(  # noqa: T201
            f"WARNING: $session_id SHOULD be a UUIDv7 and {repr(session_id)} doesn't resemble a UUID. "
            "Events with a non-UUIDv7 session ID don't count as part of any session in HogQL-based querying. Use uuid7()!"
        )
    else:
        # You can tweak the min/max accepted times below, but don't add/subtract hundreds of years
        min_accepted_unix_time_ms = int(dt.datetime(year=2010, month=1, day=1).timestamp() * 1000)
        max_accepted_unix_time_ms = int(dt.datetime(year=2029, month=12, day=31).timestamp() * 1000)
        session_id_unix_time_ms = session_id_parsed.int >> 80
        if session_id_unix_time_ms < min_accepted_unix_time_ms:
            print(  # noqa: T201
                f"WARNING: $session_id SHOULD be a UUIDv7 and {session_id_parsed}'s value appears too small to be a UUIDv7. "
                "Events with a non-UUIDv7 session ID don't count as part of any session in HogQL-based querying. Use uuid7()!"
            )
        elif session_id_unix_time_ms > max_accepted_unix_time_ms:
            print(  # noqa: T201
                f"WARNING: $session_id SHOULD be a UUIDv7 and {session_id_parsed}'s value appears too large to be a UUIDv7. "
                "Events with a non-UUIDv7 session ID don't count as part of any session in HogQL-based querying. Use uuid7()!"
            )


def _create_person(*args, **kwargs):
    """Thin wrapper — delegates to posthog.test.persons.stage_person_for_bulk_create."""
    return stage_person_for_bulk_create(*args, **kwargs)


def _create_action(**kwargs):
    team = kwargs.pop("team")
    name = kwargs.pop("name")
    properties = kwargs.pop("properties", {})
    return create_action(team=team, name=name, steps_json=[{"event": name, "properties": properties}])


class ClickhouseTestMixin(QueryMatchingTest):
    RUN_MATERIALIZED_COLUMN_TESTS = True
    # overrides the basetest in posthog/test/base.py
    # this way the team id will increment so we don't have to destroy all clickhouse tables on each test
    CLASS_DATA_LEVEL_SETUP = False
    CLASS_LEVEL_ORGANIZATION_AND_USER = True

    snapshot: Any

    @classmethod
    def setUpClass(cls) -> None:
        # Run the deferred ClickHouse setup before any test code, so query snapshots and query
        # captures never record the setup queries.
        clickhouse_test_setup.run()
        super().setUpClass()  # type: ignore[misc]

    @staticmethod
    def generalize_sql(value: str):
        """Makes sure we can snapshot our SQL - swaps concrete team_id for placeholder."""
        if "team_id," in value:
            return re.sub(r"team_id, \d+", "team_id, <TEAM_ID>", value)
        return value

    def capture_select_queries(self):
        return self.capture_queries(lambda x: re.match(r"[\s(]*(SELECT|WITH)", x, re.I) is not None)

    def capture_queries_startswith(self, query_prefixes: Union[str, tuple[str, ...]]):
        return self.capture_queries(lambda x: x.startswith(query_prefixes))

    @staticmethod
    def _strip_leading_sql_comments(sql: str) -> str:
        """Drop leading whitespace and comments (keeping any parens) so head-anchored query
        filters see the first real token. Equivalent to sqlparse.format(strip_comments=True)
        for every filter used with capture_queries — all of them match on the statement head —
        but without paying sqlparse's full-statement lexing (~100ms on large generated SQL)."""
        i, n, parens = 0, len(sql), []
        while i < n:
            char = sql[i]
            if char.isspace():
                i += 1
            elif char == "(":
                parens.append("(")
                i += 1
            elif sql.startswith("/*", i):
                end = sql.find("*/", i + 2)
                if end == -1:
                    break
                i = end + 2
            elif sql.startswith("--", i):
                newline = sql.find("\n", i)
                if newline == -1:
                    i = n
                    break
                i = newline + 1
            else:
                break
        return "".join(parens) + sql[i:]

    @contextmanager
    def capture_queries(self, query_filter: Callable[[str], bool]):
        """Capture ClickHouse queries that pass query_filter.

        The filter receives the query after stripping leading whitespace and comments (head-only
        — see _strip_leading_sql_comments). All built-in filters (capture_select_queries,
        capture_queries_startswith) are head-anchored, so this contract holds for them. Do not
        pass a filter that matches on mid-statement text; it will not see comments embedded there.
        """
        # The deferred ClickHouse setup runs its own queries, which must not land in the captured list.
        clickhouse_test_setup.run()
        queries = []

        def execute_wrapper(original_client_execute, query, *args, **kwargs):
            if query_filter(self._strip_leading_sql_comments(query)):
                queries.append(query)
            return original_client_execute(query, *args, **kwargs)

        with patch_clickhouse_client_execute(execute_wrapper):
            yield queries

    @contextmanager
    def snapshot_select_queries(self):
        with self.capture_select_queries() as queries:
            yield queries

        replace_all_numbers = getattr(self, "snapshot_replace_all_numbers", False)
        for query in queries:
            if "FROM system.columns" not in query:
                self.assertQueryMatchesSnapshot(query, replace_all_numbers=replace_all_numbers)


def run_clickhouse_statement_in_parallel(statements: list[str]) -> None:
    # Test infrastructure runs a single-node ClickHouse, so ON CLUSTER only adds
    # distributed-DDL keeper round-trips (~0.3-0.5s per statement) without changing
    # the outcome — strip it from TRUNCATEs.
    # If a CI variant ever runs multi-replica this strip must be removed or gated; without it,
    # TRUNCATE without ON CLUSTER only touches the connected node and leaves others dirty.
    statements = [
        re.sub(r"\s+ON CLUSTER\s+'?[\w-]+'?", "", stmt) if stmt.lstrip().upper().startswith("TRUNCATE") else stmt
        for stmt in statements
    ]

    clickhouse_test_setup.run()
    # Other threads wait while the deferred ClickHouse setup runs, except the DDL workers the setup starts here.
    joins_setup = clickhouse_test_setup.in_setup()

    def _execute_with_retry(stmt: str) -> None:
        max_attempts = 5
        for attempt in range(max_attempts):
            try:
                with clickhouse_test_setup.worker(joins_setup):
                    sync_execute(stmt)
                return
            except TooManyConnections:
                if attempt + 1 == max_attempts:
                    raise
                time.sleep(0.1 * (2**attempt))

    with ThreadPoolExecutor(max_workers=settings.CLICKHOUSE_CONN_POOL_MAX) as pool:
        futures = [pool.submit(_execute_with_retry, stmt) for stmt in statements]

        exceptions: list[BaseException] = []
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                driver_error = exc.__cause__ if isinstance(exc, CHQueryErrorUnknownTable) else exc
                if (
                    isinstance(driver_error, ServerException)
                    and driver_error.code == 60
                    and "posthog_test." in (driver_error.message or "")
                ):
                    continue
                exceptions.append(exc)

        if exceptions:
            raise exceptions[0]


def clickhouse_events_table_drop_statements() -> list[str]:
    statements = [
        DROP_DISTRIBUTED_EVENTS_TABLE_SQL,
        DROP_EVENTS_TABLE_SQL(),
    ]

    if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
        statements = [
            f"DROP TABLE IF EXISTS {DISTRIBUTED_EVENTS_JSON_TABLE}",
            f"DROP TABLE IF EXISTS {WRITABLE_EVENTS_JSON_TABLE}",
            f"DROP TABLE IF EXISTS {EVENTS_JSON_DATA_TABLE}",
            f"DROP TABLE IF EXISTS {WRITABLE_EVENTS_DATA_TABLE()} {ON_CLUSTER_CLAUSE()}",
            *statements,
        ]

    return statements


def clickhouse_events_data_table_sqls() -> list[str]:
    if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
        return [EVENTS_TABLE_SQL(), EVENTS_JSON_TABLE_SQL()]
    return [EVENTS_TABLE_SQL()]


def clickhouse_events_distributed_table_sqls() -> list[str]:
    if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
        return [
            DISTRIBUTED_EVENTS_TABLE_SQL(),
            WRITABLE_EVENTS_TABLE_SQL(),
            WRITABLE_EVENTS_JSON_TABLE_SQL(),
            DISTRIBUTED_EVENTS_JSON_TABLE_SQL(),
        ]
    return [DISTRIBUTED_EVENTS_TABLE_SQL()]


# A client checkout is the "ClickHouse may have changed" signal. Counted at two
# choke points: get_client_from_pool (covers sync_execute and the HTTP client)
# and ChPool.get_client itself (covers every pool instance, including
# ClickhouseCluster's own pools and module-level ch_pool users). Known paths
# that do NOT advance the counter: default_client() (system-state queries only,
# per its docstring) and rows arriving via Kafka-engine tables - if a test
# mutates data exclusively through those, its ClickhouseDestroyTablesMixin
# reset must not rely on the skip. The canary in
# posthog/test/test_conftest_cache_canaries.py fails loudly if either hook
# gets unwired.
_clickhouse_pool_checkouts = 0
_clickhouse_checkouts_at_last_reset: int | None = None


def _count_clickhouse_checkout(orig_fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    global _clickhouse_pool_checkouts
    _clickhouse_pool_checkouts += 1
    return orig_fn(*args, **kwargs)


if settings.TEST:
    get_client_from_pool._patch(_count_clickhouse_checkout)

    _original_chpool_get_client = ChPool.get_client

    @wraps(_original_chpool_get_client)
    def _counting_chpool_get_client(self: ChPool, *args: Any, **kwargs: Any) -> Any:
        global _clickhouse_pool_checkouts
        _clickhouse_pool_checkouts += 1
        return _original_chpool_get_client(self, *args, **kwargs)

    ChPool.get_client = _counting_chpool_get_client  # ty: ignore[invalid-assignment]


def _kafka_tables_for_tests() -> list[str]:
    # A Kafka engine table polls Kafka until someone drops it, so the test database only gets them for
    # AI evals, like create_clickhouse_tables in posthog/conftest.py. Without them, the materialized
    # views that read from Kafka fail with UNKNOWN_TABLE, which run_clickhouse_statement_in_parallel skips.
    if not settings.IN_EVAL_TESTING:
        return []
    return [
        KAFKA_SESSION_REPLAY_EVENTS_TABLE_SQL(),
        KAFKA_PRECALCULATED_EVENTS_TABLE_SQL(),
        KAFKA_PRECALCULATED_PERSON_PROPERTIES_TABLE_SQL(),
    ]


def reset_clickhouse_database(materialized_event_properties: tuple[str, ...] = ()) -> None:
    # Dropping tables below removes their materialized columns behind the metadata cache's back,
    # so drop the cached entries with them (mutations via materialize()/drop_column() self-invalidate).
    try:
        from ee.clickhouse.materialized_columns.columns import (  # noqa: PLC0415 — keeps the ee dep optional, like the other ee imports in this module
            MATERIALIZATION_VALID_TABLES,
            _clear_materialized_columns_cache,
        )

        for _mat_table in MATERIALIZATION_VALID_TABLES:
            _clear_materialized_columns_cache(_mat_table)
    except ModuleNotFoundError:
        pass
    drop_views_and_dictionaries = [
        DROP_RAW_SESSION_MATERIALIZED_VIEW_SQL(),
        DROP_RAW_SESSION_MATERIALIZED_VIEW_SQL_V3(),
        DROP_RAW_SESSION_MATERIALIZED_VIEW_RECORDINGS_SQL_V3(),
        DROP_RAW_SESSION_VIEW_SQL(),
        DROP_RAW_SESSION_VIEW_SQL_V3(),
        DROP_SESSION_MATERIALIZED_VIEW_SQL(),
        DROP_SESSION_VIEW_SQL(),
        DROP_CHANNEL_DEFINITION_DICTIONARY_SQL,
        DROP_WEB_PRE_AGGREGATED_TEAM_SELECTION_DICTIONARY_SQL(),
        DROP_ADHOC_EVENTS_DELETION_TABLE_SQL(),
        *[drop_sql() for drop_sql in DROP_CLEANUP_SNAPSHOT_TABLE_SQL],
        DROP_REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL(),
    ]
    drop_and_truncate_tables = [
        DROP_CHANNEL_DEFINITION_TABLE_SQL,
        DROP_WEB_PRE_AGGREGATED_TEAM_SELECTION_TABLE_SQL(),
        *clickhouse_events_table_drop_statements(),
        DROP_PERSON_TABLE_SQL,
        DROP_PROPERTY_DEFINITIONS_TABLE_SQL(),
        DROP_RAW_SESSION_SHARDED_TABLE_SQL(),
        DROP_RAW_SESSION_SHARDED_TABLE_SQL_V3(),
        DROP_RAW_SESSION_DISTRIBUTED_TABLE_SQL(),
        DROP_RAW_SESSION_DISTRIBUTED_TABLE_SQL_V3(),
        DROP_RAW_SESSION_WRITABLE_TABLE_SQL(),
        DROP_RAW_SESSION_WRITABLE_TABLE_SQL_V3(),
        DROP_SESSION_REPLAY_EVENTS_TABLE_SQL(),
        DROP_KAFKA_SESSION_REPLAY_EVENTS_TABLE_SQL(),
        DROP_SESSION_TABLE_SQL(),
        DROP_WEB_STATS_SQL(),
        DROP_WEB_BOUNCES_SQL(),
        DROP_WEB_STATS_STAGING_SQL(),
        DROP_WEB_BOUNCES_STAGING_SQL(),
        DROP_PRECALCULATED_EVENTS_SHARDED_TABLE_SQL(),
        DROP_PRECALCULATED_EVENTS_DISTRIBUTED_TABLE_SQL(),
        DROP_PRECALCULATED_EVENTS_WRITABLE_TABLE_SQL(),
        DROP_PRECALCULATED_EVENTS_KAFKA_TABLE_SQL(),
        DROP_PRECALCULATED_EVENTS_MV_SQL(),
        DROP_PRECALCULATED_PERSON_PROPERTIES_SHARDED_TABLE_SQL(),
        DROP_PRECALCULATED_PERSON_PROPERTIES_DISTRIBUTED_TABLE_SQL(),
        DROP_PRECALCULATED_PERSON_PROPERTIES_WRITABLE_TABLE_SQL(),
        DROP_PRECALCULATED_PERSON_PROPERTIES_KAFKA_TABLE_SQL(),
        DROP_PRECALCULATED_PERSON_PROPERTIES_MV_SQL(),
        DROP_PREAGGREGATION_RESULTS_TABLE_SQL(),
        DROP_SHARDED_PREAGGREGATION_RESULTS_TABLE_SQL(),
        TRUNCATE_COHORTPEOPLE_TABLE_SQL,
        TRUNCATE_EVENTS_RECENT_TABLE_SQL(),
        TRUNCATE_EVENTS_JSON_RECENT_TABLE_SQL(),
        TRUNCATE_GROUPS_TABLE_SQL,
        TRUNCATE_PERSON_DISTINCT_ID2_TABLE_SQL,
        TRUNCATE_PERSON_DISTINCT_ID_OVERRIDES_TABLE_SQL(),
        TRUNCATE_PERSON_DISTINCT_ID_TABLE_SQL,
        TRUNCATE_PERSON_STATIC_COHORT_TABLE_SQL(),
        TRUNCATE_PLUGIN_LOG_ENTRIES_TABLE_SQL,
        TRUNCATE_CUSTOM_METRICS_COUNTER_EVENTS_TABLE,
        TRUNCATE_AI_EVENTS_TABLE_SQL(),
        DROP_FLAG_EVALUATIONS_TABLE_SQL(),
        *DROP_FLAG_EVALUATIONS_PROXY_TABLES_SQL(),
        DROP_FLAG_EVALUATIONS_JSON_TABLE_SQL(),
        *DROP_FLAG_EVALUATIONS_JSON_PROXY_TABLES_SQL(),
    ]
    create_tables = [
        CHANNEL_DEFINITION_TABLE_SQL(),
        EXCHANGE_RATE_TABLE_SQL(),
        *clickhouse_events_data_table_sqls(),
        FLAG_EVALUATIONS_TABLE_SQL(),
        WRITABLE_FLAG_EVALUATIONS_TABLE_SQL(),
        DISTRIBUTED_FLAG_EVALUATIONS_TABLE_SQL(),
        FLAG_EVALUATIONS_JSON_TABLE_SQL(),
        WRITABLE_FLAG_EVALUATIONS_JSON_TABLE_SQL(),
        DISTRIBUTED_FLAG_EVALUATIONS_JSON_TABLE_SQL(),
        PERSONS_TABLE_SQL(),
        PROPERTY_DEFINITIONS_TABLE_SQL(),
        RAW_SESSIONS_TABLE_SQL(),
        SHARDED_RAW_SESSIONS_TABLE_SQL_V3(),
        WRITABLE_RAW_SESSIONS_TABLE_SQL(),
        WRITABLE_RAW_SESSIONS_TABLE_SQL_V3(),
        SESSIONS_TABLE_SQL(),
        SESSION_REPLAY_EVENTS_TABLE_SQL(),
        CREATE_CUSTOM_METRICS_COUNTER_EVENTS_TABLE,
        WEB_STATS_SQL(),
        WEB_BOUNCES_SQL(),
        WEB_STATS_SQL(table_name="web_pre_aggregated_stats_staging"),
        WEB_BOUNCES_SQL(table_name="web_pre_aggregated_bounces_staging"),
        WEB_PRE_AGGREGATED_TEAM_SELECTION_TABLE_SQL(),
        SHARDED_QUERY_LOG_ARCHIVE_V3_TABLE_SQL(),
        QUERY_LOG_ARCHIVE_V3_BUFFER_TABLE_SQL(),
        PRECALCULATED_EVENTS_SHARDED_TABLE_SQL(),
        PRECALCULATED_PERSON_PROPERTIES_SHARDED_TABLE_SQL(),
        SHARDED_PREAGGREGATION_RESULTS_TABLE_SQL(),
    ]
    run_clickhouse_statement_in_parallel(drop_views_and_dictionaries)
    run_clickhouse_statement_in_parallel(drop_and_truncate_tables)
    run_clickhouse_statement_in_parallel(create_tables)
    run_clickhouse_statement_in_parallel(
        [
            CHANNEL_DEFINITION_DICTIONARY_SQL(),
            EXCHANGE_RATE_DICTIONARY_SQL(),
            *clickhouse_events_distributed_table_sqls(),
            DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE_SQL(),
            DISTRIBUTED_RAW_SESSIONS_TABLE_SQL(),
            DISTRIBUTED_RAW_SESSIONS_TABLE_SQL_V3(),
            DISTRIBUTED_SESSIONS_TABLE_SQL(),
            DISTRIBUTED_SESSION_REPLAY_EVENTS_TABLE_SQL(),
            CREATE_CUSTOM_METRICS_COUNTERS_VIEW,
            CUSTOM_METRICS_EVENTS_RECENT_LAG_VIEW(),
            CUSTOM_METRICS_TEST_VIEW(),
            CUSTOM_METRICS_REPLICATION_QUEUE_VIEW(),
            WEB_PRE_AGGREGATED_TEAM_SELECTION_DICTIONARY_SQL(),
            DISTRIBUTED_QUERY_LOG_ARCHIVE_OPS_TABLE_SQL(),
            WRITABLE_QUERY_LOG_ARCHIVE_V3_TABLE_SQL(),
            *_kafka_tables_for_tests(),
            PRECALCULATED_EVENTS_DISTRIBUTED_TABLE_SQL(),
            PRECALCULATED_EVENTS_WRITABLE_TABLE_SQL(),
            PRECALCULATED_PERSON_PROPERTIES_DISTRIBUTED_TABLE_SQL(),
            PRECALCULATED_PERSON_PROPERTIES_WRITABLE_TABLE_SQL(),
        ]
    )
    exchange_rates_seeded = sync_execute(f"SELECT count() FROM {EXCHANGE_RATE_TABLE_NAME}")[0][0] > 0
    run_clickhouse_statement_in_parallel(
        [
            CHANNEL_DEFINITION_DATA_SQL(),
            *([] if exchange_rates_seeded else [EXCHANGE_RATE_DATA_BACKFILL_SQL()]),
            RAW_SESSIONS_TABLE_MV_SQL(),
            RAW_SESSIONS_TABLE_MV_SQL_V3(),
            RAW_SESSIONS_TABLE_MV_RECORDINGS_SQL_V3(),
            RAW_SESSIONS_CREATE_OR_REPLACE_VIEW_SQL(),
            RAW_SESSIONS_CREATE_OR_REPLACE_VIEW_SQL_V3(),
            SESSIONS_TABLE_MV_SQL(),
            SESSIONS_VIEW_SQL(),
            ADHOC_EVENTS_DELETION_TABLE_SQL(),
            *[table_sql() for table_sql in CLEANUP_SNAPSHOT_TABLE_SQL],
            REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL(),
            CUSTOM_METRICS_VIEW(include_counters=True),
            WEB_PRE_AGGREGATED_TEAM_SELECTION_DATA_SQL(),
            PRECALCULATED_EVENTS_MV_SQL(),
            PRECALCULATED_PERSON_PROPERTIES_MV_SQL(),
            QUERY_LOG_ARCHIVE_V3_MV_SQL(),
        ]
    )

    if materialized_event_properties:
        from ee.clickhouse.materialized_columns.columns import (
            materialize,  # noqa: PLC0415 — keeps the ee dep optional, like the other ee imports in this module
        )

        for property_name in materialized_event_properties:
            materialize("events", property_name)

    managed_tables = {
        match.group(1)
        for statement in (*drop_views_and_dictionaries, *drop_and_truncate_tables, *create_tables)
        if (match := _MANAGED_TABLE_STATEMENT.match(statement))
    }
    state = _read_clickhouse_table_state()
    row_counts = {name: rows for name, rows in state.row_counts.items() if name in managed_tables and rows is not None}
    global _clickhouse_reset_baseline
    _clickhouse_reset_baseline = _ClickhouseResetBaseline(
        schema=state.schema,
        row_counts=row_counts,
        mutation_counts={table: count for table, count in state.mutation_counts.items() if table in row_counts},
        materialized_event_properties=materialized_event_properties,
    )
    _mark_clickhouse_reset()


_MANAGED_TABLE_STATEMENT = re.compile(
    r"^\s*(?:DROP\s+TABLE|TRUNCATE\s+TABLE|CREATE\s+OR\s+REPLACE\s+TABLE)\s+(?:IF\s+EXISTS\s+)?(?:`?\w+`?\.)?`?(\w+)`?",
    re.IGNORECASE,
)

_CLICKHOUSE_TABLE_STATE_SQL = """
SELECT
    name,
    uuid,
    total_rows,
    (
        SELECT groupBitXor(cityHash64(table, name, type, default_kind, default_expression, comment))
        FROM system.columns
        WHERE database = currentDatabase()
    ),
    (
        SELECT groupBitXor(cityHash64(table, name, type_full, expr))
        FROM system.data_skipping_indices
        WHERE database = currentDatabase()
    ),
    (
        SELECT groupArray((table, mutations, pending))
        FROM (
            SELECT table, count() AS mutations, countIf(NOT is_done) AS pending
            FROM system.mutations
            WHERE database = currentDatabase()
            GROUP BY table
        )
    )
FROM system.tables
WHERE database = currentDatabase()
"""


@frozen
class _ClickhouseTableState:
    schema: tuple[frozenset[tuple[str, str]], int, int]
    row_counts: dict[str, int | None]
    mutation_counts: dict[str, int]
    tables_with_pending_mutations: frozenset[str]


@frozen
class _ClickhouseResetBaseline:
    schema: tuple[frozenset[tuple[str, str]], int, int]
    row_counts: dict[str, int]
    mutation_counts: dict[str, int]
    materialized_event_properties: tuple[str, ...]


_clickhouse_reset_baseline: _ClickhouseResetBaseline | None = None


def _read_clickhouse_table_state() -> _ClickhouseTableState:
    rows = sync_execute(_CLICKHOUSE_TABLE_STATE_SQL)
    _, _, _, columns_hash, indices_hash, mutations = rows[0]
    return _ClickhouseTableState(
        schema=(frozenset((name, str(uuid)) for name, uuid, *_ in rows), columns_hash, indices_hash),
        row_counts={name: total_rows for name, _, total_rows, *_ in rows},
        mutation_counts={table: count for table, count, _ in mutations},
        tables_with_pending_mutations=frozenset(table for table, _, pending in mutations if pending),
    )


def _truncate_clickhouse_tables_if_schema_unchanged(materialized_event_properties: tuple[str, ...]) -> bool:
    global _clickhouse_reset_baseline
    baseline = _clickhouse_reset_baseline
    if baseline is None or baseline.materialized_event_properties != materialized_event_properties:
        return False
    state = _read_clickhouse_table_state()
    if state.schema != baseline.schema:
        return False
    if state.tables_with_pending_mutations & baseline.row_counts.keys():
        return False
    mutation_counts = {table: count for table, count in state.mutation_counts.items() if table in baseline.row_counts}
    mutated_tables = {
        table
        for table in baseline.row_counts
        if mutation_counts.get(table, 0) != baseline.mutation_counts.get(table, 0)
    }
    tables_to_truncate: list[str] = []
    for name, baseline_rows in baseline.row_counts.items():
        if state.row_counts[name] == baseline_rows and name not in mutated_tables:
            continue
        if baseline_rows > 0:
            return False
        tables_to_truncate.append(name)
    run_clickhouse_statement_in_parallel([f"TRUNCATE TABLE {name}" for name in tables_to_truncate])
    if mutated_tables:
        _clickhouse_reset_baseline = dataclasses.replace(baseline, mutation_counts=mutation_counts)
    _mark_clickhouse_reset()
    return True


def _mark_clickhouse_reset() -> None:
    global _clickhouse_checkouts_at_last_reset
    _clickhouse_checkouts_at_last_reset = _clickhouse_pool_checkouts


def truncate_or_reset_clickhouse_database(materialized_event_properties: tuple[str, ...] = ()) -> None:
    if not _truncate_clickhouse_tables_if_schema_unchanged(materialized_event_properties):
        reset_clickhouse_database(materialized_event_properties)


def reset_clickhouse_database_if_dirty(materialized_event_properties: tuple[str, ...] = ()) -> None:
    """Reset ClickHouse only if something has checked out a ClickHouse client since
    the last reset finished; with zero checkouts the state cannot have changed and
    the reset would be a no-op costing dozens of DDL statements."""
    baseline = _clickhouse_reset_baseline
    if _clickhouse_pool_checkouts == _clickhouse_checkouts_at_last_reset and (
        baseline is None or baseline.materialized_event_properties == materialized_event_properties
    ):
        return
    truncate_or_reset_clickhouse_database(materialized_event_properties)


class ClickhouseDestroyTablesMixin(BaseTest):
    """
    To speed up tests we normally don't destroy the tables between tests, so clickhouse tables will have data from previous tests.
    Use this mixin to make sure you completely destroy the tables between tests.
    """

    clickhouse_reset_materialized_event_properties: tuple[str, ...] = ()

    def setUp(self):
        super().setUp()
        reset_clickhouse_database_if_dirty(self.clickhouse_reset_materialized_event_properties)

    def tearDown(self):
        super().tearDown()
        reset_clickhouse_database_if_dirty(self.clickhouse_reset_materialized_event_properties)


def skip_clickhouse_query_snapshots(fn: Callable) -> Callable:
    cast(Any, fn)._skip_clickhouse_query_snapshots = True
    return fn


def snapshot_clickhouse_queries(fn_or_class):
    """
    Captures and snapshots SELECT queries from test using `syrupy` library.

    Requires queries to be stable to avoid flakiness.

    Snapshots are automatically saved in a __snapshot__/*.ambr file.
    Update snapshots via --snapshot-update.
    """

    if getattr(fn_or_class, "_skip_clickhouse_query_snapshots", False):
        return fn_or_class

    # check if fn_or_class is a class
    if inspect.isclass(fn_or_class):
        # wrap every class method that starts with test_ with this decorator
        for attr in dir(fn_or_class):
            method = getattr(fn_or_class, attr)
            if callable(method) and attr.startswith("test_"):
                setattr(fn_or_class, attr, snapshot_clickhouse_queries(method))
        return fn_or_class

    @wraps(fn_or_class)
    def wrapped(self, *args, **kwargs):
        with self.capture_select_queries() as queries:
            fn_or_class(self, *args, **kwargs)

        for query in queries:
            # system.columns / system.tables reads are schema bookkeeping (materialized-column
            # discovery, events-table existence checks), not behavior worth snapshotting.
            if "FROM system.columns" not in query and "FROM system.tables" not in query:
                replace_all_numbers = getattr(self, "snapshot_replace_all_numbers", False)
                self.assertQueryMatchesSnapshot(query, replace_all_numbers=replace_all_numbers)

    return wrapped


def snapshot_clickhouse_alter_queries(fn):
    """
    Captures and snapshots ALTER queries from test using `syrupy` library.
    """

    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        with self.capture_queries_startswith("ALTER") as queries:
            fn(self, *args, **kwargs)

        for query in queries:
            if "FROM system.columns" not in query:
                self.assertQueryMatchesSnapshot(query, replace_all_numbers=True)

    return wrapped


def snapshot_clickhouse_insert_cohortpeople_queries(fn):
    """
    Captures and snapshots INSERT queries from test using `syrupy` library.
    """

    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        with self.capture_queries_startswith("INSERT INTO cohortpeople") as queries:
            fn(self, *args, **kwargs)

        for query in queries:
            if "FROM system.columns" not in query:
                self.assertQueryMatchesSnapshot(query)

    return wrapped


def snapshot_hogql_queries(fn_or_class):
    """
    Captures and snapshots HogQL queries from test using `syrupy` library.

    This decorator captures queries at the point they are built (before resolution)
    and converts them to simple HogQL syntax with virtual tables like session.$entry_pathname.

    Snapshots are automatically saved in a __snapshot__/*.ambr file.
    Update snapshots via --snapshot-update.

    Example:
        @snapshot_hogql_queries
        def test_my_query(self):
            # Your test code that executes HogQL queries
            runner = WebOverviewQueryRunner(team=self.team, query=query)
            runner.calculate()
    """
    # check if fn_or_class is a class
    if inspect.isclass(fn_or_class):
        # wrap every class method that starts with test_ with this decorator
        for attr in dir(fn_or_class):
            if callable(getattr(fn_or_class, attr)) and attr.startswith("test_"):
                setattr(fn_or_class, attr, snapshot_hogql_queries(getattr(fn_or_class, attr)))
        return fn_or_class

    @wraps(fn_or_class)
    def wrapped(self, *args, **kwargs):
        captured_queries = []
        # A paginator call reaches the executor with the page limit added, so the executor skips it.
        # Thread-local because a runner may execute its series on worker threads.
        paginating = threading.local()

        # Patch the execute_hogql_query method on the paginator to capture queries before resolution
        original_paginator_method = HogQLHasMorePaginator.execute_hogql_query

        def capture_paginator_execute(paginator_self, query, **exec_kwargs):
            # Capture the query AST before it gets resolved
            if isinstance(query, ast.SelectQuery | ast.SelectSetQuery):
                captured_queries.append(clone_expr(query))

            paginating.active = True
            try:
                return original_paginator_method(paginator_self, query=query, **exec_kwargs)
            finally:
                paginating.active = False

        # Patch the executor every call reaches, whichever way its caller imported execute_hogql_query
        original_executor_method = hogql_query_module.HogQLQueryExecutor.execute

        def capture_executor_execute(executor_self):
            # Capture the query AST before it gets resolved
            if not getattr(paginating, "active", False) and isinstance(
                executor_self.query, ast.SelectQuery | ast.SelectSetQuery
            ):
                captured_queries.append(clone_expr(executor_self.query))

            return original_executor_method(executor_self)

        # Annotated because the two patches have different types, which join to object.
        patches: list[AbstractContextManager[Any]] = [
            patch.object(HogQLHasMorePaginator, "execute_hogql_query", capture_paginator_execute),
            patch.object(hogql_query_module.HogQLQueryExecutor, "execute", capture_executor_execute),
        ]

        # Apply all patches
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)

            fn_or_class(self, *args, **kwargs)

        # Convert each captured query to HogQL and snapshot it
        for query_ast in captured_queries:
            # Use prepare_and_print_ast with hogql dialect to get the simple logical view
            context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
            hogql, _ = prepare_and_print_ast(query_ast, context=context, dialect="hogql")

            # Format the HogQL query for better readability
            formatted_hogql = hogql.strip()

            # Use a custom snapshot with .hogql extension to separate from ClickHouse snapshots
            # This creates a separate file like test_foo.hogql.ambr instead of test_foo.ambr
            assert formatted_hogql == self.snapshot(extension_class=HogQLSnapshotExtension)

    return wrapped


class HogQLSnapshotExtension(AmberSnapshotExtension):
    """Custom syrupy extension for HogQL snapshots to use separate files."""

    file_extension = "hogql.ambr"

    @classmethod
    def serialize(cls, data, **kwargs):
        """Serialize the HogQL query."""
        # Format the query for readability
        formatted = _format_sql_for_snapshot(data)
        return f"'''\n{formatted}\n'''\n"


def also_test_with_different_timezones(fn):
    """
    Runs the test thrice: 1. with UTC as the project timezone, 2. with UTC-7, 3. with UTC+9.
    This is intended for catching bugs around timezone handling.
    """

    def fn_minus_utc(self, *args, **kwargs):
        self.team.timezone = "America/Phoenix"  # UTC-7. Arizona does not observe DST, which is good for determinism
        self.team.save()
        fn(self, *args, **kwargs)

    def fn_plus_utc(self, *args, **kwargs):
        self.team.timezone = "Asia/Tokyo"  # UTC+9. Japan does not observe DST, which is good for determinism
        self.team.save()
        fn(self, *args, **kwargs)

    # To add the test, we inspect the frame this function was called in and add the test there
    frame_locals: Any = _get_decorated_class_body_locals()
    frame_locals[f"{fn.__name__}_minus_utc"] = fn_minus_utc
    frame_locals[f"{fn.__name__}_plus_utc"] = fn_plus_utc

    return fn


def also_test_with_person_on_events_v2(fn):
    @override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=True)
    def fn_with_poe_v2(self, *args, **kwargs):
        fn(self, *args, **kwargs)

    # To add the test, we inspect the frame this function was called in and add the test there
    frame_locals: Any = _get_decorated_class_body_locals()
    frame_locals[f"{fn.__name__}_poe_v2"] = fn_with_poe_v2

    return fn


@contextmanager
def patch_clickhouse_client_execute(execute_wrapper):
    @contextmanager
    def get_client(orig_fn, *args, **kwargs):
        with orig_fn(*args, **kwargs) as client:
            original_client_execute = client.execute
            wrapped_execute = lambda query, *args, **kwargs: execute_wrapper(
                original_client_execute, query, *args, **kwargs
            )
            with patch.object(client, "execute", wraps=wrapped_execute) as _:
                yield client

    with get_client_from_pool._temp_patch(get_client):
        yield


def _create_insight(
    team: Team, insight_filters: dict[str, Any], dashboard_filters: dict[str, Any]
) -> tuple[Insight, Dashboard, DashboardTile]:
    dashboard = Dashboard.objects.create(team=team, filters=dashboard_filters)
    insight = Insight.objects.create(team=team, filters=insight_filters)
    dashboard_tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)
    return insight, dashboard, dashboard_tile


# Populate the person_overrides table with an override from the person_id
# for a person with a given distinct ID `distinct_id_from` to a given distinct ID
# `distinct_id_to` such that with person_on_events_mode set to V2_ENABLED these
# persons will both count as 1
def create_person_id_override_by_distinct_id(
    distinct_id_from: str, distinct_id_to: str, team_id: int, version: int = 0
):
    # XXX: No guarantees that data has been written to ``person_distinct_id2``
    # in tests, so just assume that the data in ``events`` is up-to-date.
    person_ids_result = sync_execute(
        f"""
        SELECT DISTINCT person_id
        FROM events
        WHERE team_id = {team_id} AND distinct_id = '{distinct_id_to}'
        """
    )

    [person_id_to] = person_ids_result[0]

    sync_execute(
        f"""
        INSERT INTO person_distinct_id_overrides (team_id, distinct_id, person_id, version)
        VALUES ({team_id}, '{distinct_id_from}', '{person_id_to}', {version})
    """
    )
