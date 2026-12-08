import uuid

from posthog.test.base import BaseTest, ClickhouseTestMixin, cleanup_materialized_columns, materialized

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers, PersonsOnEventsMode

from posthog.hogql.context import HogQLContext
from posthog.hogql.database.schema.web_analytics_preaggregated import (
    WebBouncesDimensionalPreAggregatedTable,
    WebStatsDimensionalPreAggregatedTable,
)
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import HogQLQueryExecutor, execute_hogql_query
from posthog.hogql.restricted_properties import WEB_DIMENSIONAL_MIRRORED_COLUMNS

from posthog.constants import AvailableFeature
from posthog.models.event.util import create_event
from posthog.models.user import User

from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.property_access_control import PropertyAccessLevel
from products.event_definitions.backend.models import PropertyDefinition

# Columns that hold no event or session property value: keys and aggregate states.
_WEB_DIMENSIONAL_UNMIRRORED_COLUMNS = frozenset(
    {
        "period_bucket",
        "team_id",
        "job_id",
        "persons_uniq_state",
        "pageviews_count_state",
        "sessions_uniq_state",
        "bounces_count_state",
        "total_session_duration_state",
        "total_session_count_state",
        "bounce_eligible_sessions_state",
    }
)


class TestWebDimensionalMirrorCoverage(SimpleTestCase):
    @parameterized.expand(
        [
            ("stats", WebStatsDimensionalPreAggregatedTable),
            ("bounces", WebBouncesDimensionalPreAggregatedTable),
        ]
    )
    def test_every_dimension_column_is_mapped_or_listed_safe(self, _name: str, table_class: type) -> None:
        dimension_columns = table_class().fields.keys() - _WEB_DIMENSIONAL_UNMIRRORED_COLUMNS

        assert dimension_columns - WEB_DIMENSIONAL_MIRRORED_COLUMNS.keys() == set()


class TestRestrictPropertiesInHogQL(BaseTest):
    """Integration tests for property-level access control in HogQL query compilation."""

    def setUp(self):
        super().setUp()
        # Query-time enforcement requires the PROPERTY_ACCESS_CONTROL entitlement.
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self.event_prop = PropertyDefinition.objects.create(
            team=self.team,
            name="secret_field",
            property_type="String",
            type=PropertyDefinition.Type.EVENT,
        )
        self.unrestricted_prop = PropertyDefinition.objects.create(
            team=self.team,
            name="public_field",
            property_type="String",
            type=PropertyDefinition.Type.EVENT,
        )

    def _compile_select_with_values(self, query: str, user=None) -> tuple[str, dict]:
        if user is None:
            user = self.user
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=user,
            enable_select_queries=True,
        )
        node = parse_select(query)
        sql, _ = prepare_and_print_ast(node, context=context, dialect="clickhouse")
        return sql, context.values

    def _compile_select(self, query: str, user=None) -> str:
        sql, _ = self._compile_select_with_values(query, user)
        return sql

    def _assert_value_present(self, values: dict, expected: str) -> None:
        # Restricted keys are now passed to JSONDropKeys as a single list parameter,
        # so we may need to look inside list values as well as scalar values.
        for v in values.values():
            if v == expected:
                return
            if isinstance(v, list) and expected in v:
                return
        raise AssertionError(f"Expected {expected!r} in values (scalars or lists), got {values!r}")

    def test_no_restrictions_passes_through(self):
        sql = self._compile_select("SELECT properties.secret_field FROM events")
        assert "secret_field" in sql

    def test_read_level_passes_through(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.READ.value,
        )
        sql = self._compile_select("SELECT properties.secret_field FROM events")
        assert "secret_field" in sql

    @parameterized.expand([("events",), ("posthog.ai_events",)])
    def test_denied_event_property_is_stripped_silently(self, table_name: str) -> None:
        # A restricted property reads as NULL rather than raising. Explicit access (``properties.secret_field``)
        # compiles to a constant NULL — the value is never extracted from the blob, and the key never appears, inline
        # or as a parameter.
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values(f"SELECT properties.secret_field FROM {table_name}")
        assert "NULL AS secret_field" in sql
        assert "JSONExtract" not in sql  # the restricted value is never read from the blob
        assert "JSONDropKeys" not in sql  # no redundant drop-then-extract
        assert "'secret_field'" not in sql
        assert not any("secret_field" in str(v) for v in values.values())

    @parameterized.expand(
        [
            ("field_access", "SELECT properties.`customer%2Essn` AS x FROM events"),
            (
                "json_extract_in_where",
                "SELECT count() FROM events WHERE JSONExtractString(properties, 'customer%2Essn') = '1'",
            ),
        ]
    )
    def test_denied_dotted_property_is_stripped_under_its_encoded_name(self, _name: str, query: str) -> None:
        # The native table stores the flat key `customer.ssn` under the path `customer%2Essn`.
        dotted_prop = PropertyDefinition.objects.create(
            team=self.team, name="customer.ssn", property_type="String", type=PropertyDefinition.Type.EVENT
        )
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=dotted_prop, access_level=PropertyAccessLevel.NONE.value
        )
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=self.user,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(useNewEventsSchema=True),
        )
        sql, _ = prepare_and_print_ast(parse_select(query), context=context, dialect="clickhouse")
        assert "customer" not in sql

    def test_allowed_property_not_affected(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql = self._compile_select("SELECT properties.public_field FROM events")
        assert "public_field" in sql

    def test_mixed_denied_and_allowed_strips_only_denied(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values(
            "SELECT properties.secret_field, properties.public_field FROM events"
        )
        assert "NULL AS secret_field" in sql
        assert "public_field" in sql
        assert "'secret_field'" not in sql
        assert "JSONDropKeys" not in sql
        assert not any("secret_field" in str(v) for v in values.values())

    @parameterized.expand(
        [
            ("unrestricted_key", "properties.public_field", "secret_field", False),
            ("unrestricted_nested_key", "properties.public_field.inner", "secret_field", False),
            (
                "json_function_with_unrestricted_key",
                "JSONExtractString(properties, 'public_field')",
                "secret_field",
                False,
            ),
            ("json_has_unrestricted_key", "JSONHas(properties, 'public_field')", "secret_field", False),
            ("json_function_with_user_alias", "JSONHas(properties AS p, 'public_field') AS h, p", "secret_field", True),
            ("sibling_of_dotted_restriction", "properties.`customer.name`", "customer.ssn", False),
            ("parent_of_dotted_restriction", "properties.customer", "customer.ssn", True),
            ("flat_key_under_restriction", "properties.`secret_field.inner`", "secret_field", True),
            ("json_function_reads_parent", "JSONExtractRaw(properties, 'customer')", "customer.ssn", True),
            ("json_function_reads_by_position", "JSONExtractRaw(properties, 1)", "secret_field", True),
            ("json_function_whole_document", "JSONExtractKeys(properties)", "secret_field", True),
            (
                "json_extract_with_type_only",
                "JSONExtract(properties, 'Tuple(secret_field String)')",
                "secret_field",
                True,
            ),
        ]
    )
    def test_key_read_keeps_json_drop_keys_only_when_it_overlaps_a_restriction(
        self, _name: str, expression: str, restricted_key: str, expect_mask: bool
    ) -> None:
        self.event_prop.name = restricted_key
        self.event_prop.save()
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=self.user,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(useNewEventsSchema=False),
        )
        sql, _ = prepare_and_print_ast(
            parse_select(f"SELECT {expression} AS x FROM events"), context=context, dialect="clickhouse"
        )
        assert ("JSONDropKeys" in sql) is expect_mask, sql

    @parameterized.expand(
        [
            ("event", PropertyDefinition.Type.EVENT, "properties"),
            ("person", PropertyDefinition.Type.PERSON, "person.properties"),
        ]
    )
    def test_native_document_search_masks_restricted_properties(
        self, _name: str, property_type: PropertyDefinition.Type, document: str
    ) -> None:
        self.event_prop.type = property_type
        self.event_prop.save()
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=self.user,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(
                useNewEventsSchema=True,
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
            ),
        )
        sql, _ = prepare_and_print_ast(
            parse_select(f"SELECT event FROM events WHERE toString({document}) ILIKE '%hidden%'"),
            context=context,
            dialect="clickhouse",
        )
        assert "JSONDropKeys" in sql
        assert "JSONAllValues" not in sql

    def test_user_override_allows_access(self):
        # default: none
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # user-specific: read_write
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.READ_WRITE.value,
            organization_member=self.organization_membership,
        )
        sql = self._compile_select("SELECT properties.secret_field FROM events")
        assert "secret_field" in sql

    def test_denied_person_property_is_stripped_silently(self):
        # A restricted person property reads as NULL rather than raising. Through the PoE join it resolves to
        # ``argMax(tuple(NULL), ...)`` inside the subquery, so the value is never extracted and the same query produces
        # consistent (NULL) output across PoE modes.
        person_prop = PropertyDefinition.objects.create(
            team=self.team,
            name="secret_person_field",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=person_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values("SELECT person.properties.secret_person_field FROM events")
        assert "JSONExtract" not in sql  # the restricted value is never read from the blob
        assert "JSONDropKeys" not in sql
        assert "'secret_person_field'" not in sql
        assert not any("secret_person_field" in str(v) for v in values.values())

    def test_no_user_context_uses_default_rules(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=None,
            enable_select_queries=True,
        )
        node = parse_select("SELECT properties.secret_field FROM events")
        sql, _ = prepare_and_print_ast(node, context=context, dialect="clickhouse")
        # default rules still apply without a user — the restricted property reads as NULL
        assert "NULL AS secret_field" in sql
        assert "JSONExtract" not in sql
        assert "'secret_field'" not in sql
        assert not any("secret_field" in str(v) for v in context.values.values())

    @parameterized.expand([("user_argument", True, False), ("context_user", False, True)])
    def test_executor_applies_member_rule_from_either_user(
        self, _name: str, pass_user_argument: bool, pass_context_user: bool
    ) -> None:
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
            organization_member=self.organization_membership,
        )
        executor = HogQLQueryExecutor(
            query="SELECT properties.secret_field FROM events",
            team=self.team,
            user=self.user if pass_user_argument else None,
            context=HogQLContext(team_id=self.team.pk, user=self.user if pass_context_user else None),
        )
        sql, context = executor.generate_clickhouse_sql()
        assert "NULL AS secret_field" in sql
        assert "JSONExtract" not in sql
        assert not any("secret_field" in str(v) for v in context.values.values())

    def test_executor_refuses_a_context_user_that_differs_from_the_user_argument(self) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@example.com", None)
        with self.assertRaises(ValueError):
            HogQLQueryExecutor(
                query="SELECT 1",
                team=self.team,
                user=self.user,
                context=HogQLContext(team_id=self.team.pk, user=other_user),
            )

    def test_non_property_fields_not_affected(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql = self._compile_select("SELECT event, timestamp FROM events")
        assert "event" in sql
        assert "timestamp" in sql

    def test_denied_property_in_where_is_stripped(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # the WHERE clause compiles, but the restricted property reads as NULL, so the comparison is against NULL (never
        # against the column or the blob) and matches no rows
        sql, values = self._compile_select_with_values("SELECT event FROM events WHERE properties.secret_field = 'foo'")
        assert "equals(NULL," in sql
        assert "JSONExtract" not in sql
        assert "JSONDropKeys" not in sql
        assert "'secret_field'" not in sql
        assert not any("secret_field" in str(v) for v in values.values())

    def test_select_star_works_with_restrictions(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # SELECT * should work because it expands to top-level columns,
        # not individual properties
        sql = self._compile_select("SELECT * FROM events")
        assert "event" in sql

    def test_role_override_allows_access(self):
        from products.access_control.backend.models.role import Role, RoleMembership

        self.organization.available_product_features = [
            {"name": feature, "key": feature}
            for feature in (AvailableFeature.PROPERTY_ACCESS_CONTROL, AvailableFeature.ROLE_BASED_ACCESS)
        ]
        self.organization.save()
        role = Role.objects.create(name="Analyst", organization=self.organization)
        RoleMembership.objects.create(role=role, user=self.user, organization_member=self.organization_membership)

        # default: none
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # role: read_write
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.READ_WRITE.value,
            role=role,
        )
        sql = self._compile_select("SELECT properties.secret_field FROM events")
        assert "secret_field" in sql

    def test_silent_strip_does_not_leak_access_control_information(self):
        # The compiled SQL must not reveal that a property was hidden — an attacker must not be able to tell "this
        # property exists but I can't see it" apart from "this property doesn't exist". The restricted read is a constant
        # NULL, so the key name appears nowhere: not as an inline literal, not as a parameter.
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values("SELECT properties.secret_field FROM events")
        assert "'secret_field'" not in sql
        for forbidden_word in ["restricted", "denied", "permission", "not allowed"]:
            assert forbidden_word not in sql.lower(), f"SQL leaks access control info: '{sql}'"
        assert not any("secret_field" in str(v) for v in values.values())

    @parameterized.expand(
        [
            ("events_properties", "SELECT properties FROM events", PropertyDefinition.Type.EVENT, "secret_field", None),
            ("events_star", "SELECT * FROM events", PropertyDefinition.Type.EVENT, "secret_field", None),
            (
                "ai_properties",
                "SELECT properties FROM posthog.ai_events",
                PropertyDefinition.Type.EVENT,
                "secret_field",
                None,
            ),
            ("ai_star", "SELECT * FROM posthog.ai_events", PropertyDefinition.Type.EVENT, "$ai_input", "input"),
            (
                "events_person_properties",
                "SELECT person.properties FROM events",
                PropertyDefinition.Type.PERSON,
                "secret_person_field",
                None,
            ),
        ]
    )
    def test_restricted_properties_blob_uses_json_drop_keys(
        self,
        _name: str,
        query: str,
        property_type: int,
        restricted_key: str,
        masked_column: str | None,
    ) -> None:
        property_definition = self.event_prop
        if property_type == PropertyDefinition.Type.PERSON:
            property_definition = PropertyDefinition.objects.create(
                team=self.team,
                name=restricted_key,
                property_type="String",
                type=PropertyDefinition.Type.PERSON,
            )
        elif property_definition.name != restricted_key:
            property_definition.name = restricted_key
            property_definition.save()

        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=property_definition,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values(query)
        assert "JSONDropKeys" in sql
        assert restricted_key not in sql
        self._assert_value_present(values, restricted_key)
        if masked_column is not None:
            assert f"NULL AS {masked_column}" in sql

    @parameterized.expand(
        [
            ("input", "$ai_input", "a.input"),
            ("nested_input", "$ai_input", "a.input[1].content"),
            ("output_choices", "$ai_output_choices", "a.output_choices"),
            ("model", "$ai_model", "a.model"),
            ("tokens", "$ai_input_tokens", "a.input_tokens"),
            ("cost", "$ai_total_cost_usd", "a.total_cost_usd"),
            ("error", "$ai_is_error", "a.is_error"),
            ("state length", "$ai_input_state", "a.input_state_length", "input_state.size"),
        ]
    )
    def test_ai_column_and_nested_reads_use_the_canonical_property_rule(
        self, _name: str, property_name: str, expression: str, printed_column: str | None = None
    ) -> None:
        self.event_prop.name = property_name
        self.event_prop.save()
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )

        sql = self._compile_select(
            f"SELECT {expression} AS restricted_value FROM posthog.ai_events AS a WHERE {expression} IS NULL"
        )

        assert "NULL AS restricted_value" in sql
        assert "JSONExtract" not in sql
        assert (printed_column or expression.split("[")[0]) not in sql

    @parameterized.expand(
        [
            ("stats_pathname", "web_stats_dimensional_preaggregated", "pathname", "$pathname"),
            ("stats_viewport", "web_stats_dimensional_preaggregated", "viewport_width", "$viewport_width"),
            ("bounces_country", "web_bounces_dimensional_preaggregated", "country_code", "$geoip_country_code"),
            ("bounces_metadata", "web_bounces_dimensional_preaggregated", "mat_metadata_backend", "metadata.backend"),
            ("stats_metadata_parent", "web_stats_dimensional_preaggregated", "mat_metadata_loggedIn", "metadata"),
            ("stats_entry_pathname", "web_stats_dimensional_preaggregated", "entry_pathname", "$pathname"),
            ("bounces_end_pathname", "web_bounces_dimensional_preaggregated", "end_pathname", "$pathname"),
            ("stats_end_pathname_url", "web_stats_dimensional_preaggregated", "end_pathname", "$current_url"),
            (
                "bounces_referring_domain",
                "web_bounces_dimensional_preaggregated",
                "referring_domain",
                "$referring_domain",
            ),
            ("stats_utm_source", "web_stats_dimensional_preaggregated", "utm_source", "utm_source"),
        ]
    )
    def test_web_dimensional_columns_use_the_source_property_rule(
        self, _name: str, table_name: str, column: str, property_name: str
    ) -> None:
        self.event_prop.name = property_name
        self.event_prop.save()
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )

        sql = self._compile_select(
            f"SELECT {column} AS restricted_value, host FROM {table_name} WHERE {column} = 'x' OR {column} IS NULL"
        )

        assert "NULL AS restricted_value" in sql
        assert f"{table_name}.{column}" not in sql
        assert f"{table_name}.host" in sql

    def test_ai_json_content_is_not_an_event_property(self) -> None:
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )

        sql = self._compile_select("SELECT input.secret_field FROM posthog.ai_events")

        assert "JSONExtract" in sql
        assert "NULL AS secret_field" not in sql

    def test_properties_blob_no_wrapping_without_restrictions(self):
        sql = self._compile_select("SELECT properties FROM events")
        assert "JSONDropKeys" not in sql

    def test_properties_blob_strips_multiple_restricted_keys(self):
        another_prop = PropertyDefinition.objects.create(
            team=self.team,
            name="another_secret",
            property_type="String",
            type=PropertyDefinition.Type.EVENT,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=another_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values("SELECT properties FROM events")
        assert "JSONDropKeys" in sql
        assert "another_secret" not in sql
        assert "secret_field" not in sql
        self._assert_value_present(values, "another_secret")
        self._assert_value_present(values, "secret_field")

    @parameterized.expand([("persons",), ("raw_persons",)])
    def test_persons_tables_properties_blob_strips_restricted_keys(self, table_name: str):
        person_prop = PropertyDefinition.objects.create(
            team=self.team,
            name="secret_person_field",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=person_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values(f"SELECT properties FROM {table_name}")
        assert "JSONDropKeys" in sql
        assert "secret_person_field" not in sql
        self._assert_value_present(values, "secret_person_field")

    def test_event_restriction_does_not_affect_person_properties_blob(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # restricting an event property should not wrap person.properties in JSONDropKeys
        sql = self._compile_select("SELECT person.properties FROM events")
        assert "JSONDropKeys" not in sql

    def _restrict_group_property(self, name: str = "arr", group_type_index: int = 0) -> None:
        group_prop = PropertyDefinition.objects.create(
            team=self.team,
            name=name,
            property_type="Numeric",
            type=PropertyDefinition.Type.GROUP,
            group_type_index=group_type_index,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=group_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )

    @parameterized.expand([("groups",), ("raw_groups",)])
    def test_groups_tables_properties_blob_strips_restricted_keys(self, table_name: str):
        # The groups blob (`group_properties`) was read unscrubbed, so `SELECT properties FROM groups` returned a group
        # property an admin had restricted.
        self._restrict_group_property()
        sql, values = self._compile_select_with_values(f"SELECT properties FROM {table_name}")
        assert "JSONDropKeys" in sql
        assert "arr" not in sql
        self._assert_value_present(values, "arr")

    def test_denied_group_property_read_is_not_extracted(self):
        # `SELECT properties.arr FROM groups` used to compile to a real JSON read of the restricted key.
        self._restrict_group_property()
        sql, values = self._compile_select_with_values("SELECT properties.arr FROM groups")
        # The lazy groups table hoists the read into its argMax subquery, where the restricted value is a constant NULL.
        assert "JSONExtract" not in sql
        assert "'arr'" not in sql
        assert not any("arr" in str(v) for v in values.values())

    def test_system_groups_properties_blob_strips_restricted_keys(self):
        self._restrict_group_property()
        sql, values = self._compile_select_with_values("SELECT group_properties FROM system.groups")
        assert "JSONDropKeys" in sql
        assert "arr" not in sql
        self._assert_value_present(values, "arr")

    def test_denied_system_group_property_read_is_not_extracted(self):
        self._restrict_group_property()
        sql, values = self._compile_select_with_values("SELECT group_properties.arr FROM system.groups")
        assert "JSONExtract" not in sql
        assert "'arr'" not in sql
        assert not any("arr" in str(value) for value in values.values())

    def test_group_restriction_only_applies_to_matching_group_type(self):
        self._restrict_group_property(group_type_index=0)
        sql = self._compile_select("SELECT goe_1.properties.arr FROM events")
        assert "JSONExtract" in sql
        assert "arr" in sql

    @parameterized.expand(
        [
            ("groups_lazy_join", "SELECT group_0.properties FROM events"),
            ("group_on_events", "SELECT goe_0.properties FROM events"),
        ]
    )
    def test_group_properties_blob_on_events_strips_restricted_keys(self, _case_name: str, query: str):
        # Group properties reachable from events — through the groups lazy join and through the group-on-events blob
        # columns — must be scrubbed too, or the restriction is one join away from bypassed.
        self._restrict_group_property()
        sql, values = self._compile_select_with_values(query)
        assert "JSONDropKeys" in sql
        assert "arr" not in sql
        self._assert_value_present(values, "arr")

    def test_group_restriction_does_not_affect_event_properties_blob(self):
        self._restrict_group_property()
        sql = self._compile_select("SELECT properties FROM events")
        assert "JSONDropKeys" not in sql

    def test_restrictions_do_not_affect_non_event_or_person_tables(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # the groups table has a StringJSONDatabaseField named "properties",
        # but restrictions should only apply to events/persons tables
        sql = self._compile_select("SELECT properties FROM groups")
        assert "JSONDropKeys" not in sql

    def test_explicit_property_access_on_non_event_table_not_blocked(self):
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # accessing properties.secret_field on the groups table should not raise,
        # even though "secret_field" is restricted on the events table
        sql = self._compile_select("SELECT properties.secret_field FROM groups")
        assert "secret_field" in sql

    def test_column_aliased_properties_blob_still_uses_json_drop_keys(self):
        # regression: ColumnAliasedTableType (``FROM events AS e(uuid, event, properties_alias)``)
        # exposed ``properties`` under a different AST name; the guard previously compared the
        # alias to "properties" and skipped JSONDropKeys, leaking restricted keys.
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values("SELECT e.c FROM events AS e (a, b, c)")
        assert "JSONDropKeys" in sql
        assert "secret_field" not in sql
        self._assert_value_present(values, "secret_field")

    def test_column_aliased_explicit_property_access_is_stripped(self):
        # regression: explicit access ``e.c.secret_field`` (where ``c`` aliases ``properties``) reads as NULL, matching
        # the unaliased case.
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        sql, values = self._compile_select_with_values("SELECT e.c.secret_field FROM events AS e (a, b, c)")
        assert "NULL AS secret_field" in sql
        assert "JSONExtract" not in sql
        assert "JSONDropKeys" not in sql
        assert "'secret_field'" not in sql
        assert not any("secret_field" in str(v) for v in values.values())

    @parameterized.expand(
        [
            ("disabled_joined", PersonsOnEventsMode.DISABLED),
            ("poe_no_override", PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS),
            ("poe_override", PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS),
            ("override_joined", PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED),
        ]
    )
    def test_person_property_access_is_consistent_across_poe_modes(
        self, _case_name: str, persons_on_events_mode: PersonsOnEventsMode
    ):
        # regression: previously, ``person.properties.email`` raised a ResolutionError in joined mode but silently
        # returned an empty value in PoE mode. The intended behaviour is consistent across modes — a restricted property
        # reads as NULL regardless of how person properties are sourced.
        person_prop = PropertyDefinition.objects.create(
            team=self.team,
            name="email",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=person_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=self.user,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(personsOnEventsMode=persons_on_events_mode),
        )
        node = parse_select("SELECT uuid, event, person.properties.email FROM events")
        sql, _ = prepare_and_print_ast(node, context=context, dialect="clickhouse")
        # the restricted value is never extracted, in any PoE mode, and the key never leaks
        assert "JSONExtract" not in sql
        assert "JSONDropKeys" not in sql
        assert "'email'" not in sql
        assert not any("email" in str(v) for v in context.values.values())


class TestRestrictedPropertyWithMaterializedColumn(ClickhouseTestMixin, BaseTest):
    """A restricted property that also has a materialized column must not be readable through that column.

    The materialized column holds the raw value and bypasses the JSONDropKeys blob scrub, so reading or comparing it
    directly is an information-disclosure leak. Every path (value read, comparison, key-existence) must decline the
    materialized column for a restricted property and fall back to the scrubbed JSON blob.
    """

    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self.event_prop = PropertyDefinition.objects.create(
            team=self.team,
            name="secret_field",
            property_type="String",
            type=PropertyDefinition.Type.EVENT,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.event_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )

    def _compile_select(self, query: str) -> str:
        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True)
        sql, _ = prepare_and_print_ast(parse_select(query), context=context, dialect="clickhouse")
        return sql

    def test_restricted_materialized_property_in_where_is_not_read_from_column(self):
        self.addCleanup(cleanup_materialized_columns)
        with materialized("events", "secret_field", is_nullable=False):
            sql = self._compile_select("SELECT event FROM events WHERE properties.secret_field = 'foo'")
        # The comparison must NOT read the bare materialized column — that bypasses the JSONDropKeys scrub and lets a
        # user without access probe the value. It must go through the scrubbed blob (or a constant) instead.
        assert "mat_secret_field" not in sql, f"restricted property leaked via materialized column: {sql}"

    def test_restricted_materialized_property_read_is_not_read_from_column(self):
        self.addCleanup(cleanup_materialized_columns)
        with materialized("events", "secret_field", is_nullable=False):
            sql = self._compile_select("SELECT properties.secret_field FROM events")
        assert "mat_secret_field" not in sql, f"restricted property leaked via materialized column: {sql}"


class TestRestrictedPersonPropertiesBlobQuery(ClickhouseTestMixin, BaseTest):
    def test_empty_person_properties_row_does_not_fail_the_masked_query(self):
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        person_prop = PropertyDefinition.objects.create(
            team=self.team,
            name="email",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=person_prop,
            access_level=PropertyAccessLevel.NONE.value,
        )
        create_event(
            event_uuid=uuid.uuid4(),
            event="$pageview",
            team=self.team,
            distinct_id="with-person-properties",
            person_properties={"email": "user@example.com", "name": "Example"},
        )
        create_event(
            event_uuid=uuid.uuid4(), event="$pageview", team=self.team, distinct_id="without-person-properties"
        )

        response = execute_hogql_query(
            # Scope to this test's distinct_ids so events left in ClickHouse by other tests don't leak in.
            "SELECT distinct_id, person.properties FROM events "
            "WHERE distinct_id IN ('with-person-properties', 'without-person-properties') "
            "ORDER BY distinct_id",
            team=self.team,
            user=self.user,
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
                useNewEventsSchema=False,
            ),
        )

        assert response.results == [("with-person-properties", '{"name":"Example"}'), ("without-person-properties", "")]
