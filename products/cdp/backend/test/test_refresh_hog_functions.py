import json
from io import StringIO
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import ANY, patch

from django.core.management import CommandError, call_command
from django.test import override_settings

from parameterized import parameterized

from posthog.hogql.compiler.bytecode_signing import TEMPLATE_SCOPE, verify_bytecode

from posthog.models import Team

from products.cdp.backend.filters import RUNTIME_CONTRACT
from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.cdp.backend.services.hog_function_refresh import unsigned_programs
from products.cdp.backend.validation import generate_template_bytecode


class TestRefreshHogFunctions(BaseTest):
    def setUp(self):
        super().setUp()

        # Create additional teams for testing
        self.team2 = Team.objects.create(organization=self.organization, name="Test Team 2")

        # Create HogFunctions for testing
        with patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers"):
            self.hog_function1 = HogFunction.objects.create(
                team=self.team,
                name="Test Function 1",
                type="destination",
                description="Test Description 1",
                hog="return event",
                enabled=True,
            )

            self.hog_function2 = HogFunction.objects.create(
                team=self.team,
                name="Test Function 2",
                type="transformation",
                description="Test Description 2",
                hog="return event",
                enabled=True,
            )

            self.hog_function3 = HogFunction.objects.create(
                team=self.team2,
                name="Test Function 3",
                type="destination",
                description="Test Description 3",
                hog="return event",
                enabled=True,
            )

            # Create disabled function - should also be processed
            self.disabled_function = HogFunction.objects.create(
                team=self.team,
                name="Disabled Function",
                type="destination",
                enabled=False,
            )

            # Create deleted function - should not be processed
            self.deleted_function = HogFunction.objects.create(
                team=self.team,
                name="Deleted Function",
                type="destination",
                enabled=True,
                deleted=True,
            )

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_refresh_all_hog_functions(self, mock_reload):
        """Test refreshing all non-deleted destination HogFunctions (both enabled and disabled) across all teams."""

        out = StringIO()
        call_command("refresh_hog_functions", stdout=out)

        # Should have refreshed 3 destination functions
        # (hog_function1, hog_function3, disabled_function)
        # The transformation hog_function2 and deleted_function should be excluded
        assert mock_reload.call_count == 3

        output = out.getvalue()
        self.assertIn("Found 3 HogFunctions to process", output)
        self.assertIn("Processed: 3", output)
        self.assertIn("Updated: 3", output)
        self.assertIn("Errors: 0", output)

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_refresh_by_team_id(self, mock_reload):
        """Test refreshing destination HogFunctions for a specific team."""

        out = StringIO()
        call_command("refresh_hog_functions", team_id=self.team.id, stdout=out)

        # Should have refreshed destination functions from team1 (hog_function1, disabled_function)
        # The transformation hog_function2 and deleted_function should be excluded
        assert mock_reload.call_count == 2

        output = out.getvalue()
        self.assertIn(f"Processing HogFunctions for team: {self.team.id}", output)
        self.assertIn("Found 2 HogFunctions to process", output)
        self.assertIn("Updated: 2", output)

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_refresh_by_hog_function_id(self, mock_reload):
        """Test refreshing a specific HogFunction by ID."""

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(self.hog_function1.id), stdout=out)

        # Should have refreshed only the specific function
        assert mock_reload.call_count == 1

        output = out.getvalue()
        self.assertIn(f"Processing single HogFunction: {self.hog_function1.id}", output)
        self.assertIn("Found 1 HogFunctions to process", output)
        self.assertIn("Updated: 1", output)

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_nonexistent_team_id(self, mock_reload):
        """Test handling of nonexistent team ID."""

        out = StringIO()
        call_command("refresh_hog_functions", team_id=99999, stdout=out)

        assert mock_reload.call_count == 0

        output = out.getvalue()
        self.assertIn("Found 0 HogFunctions to process", output)
        self.assertIn("No HogFunctions found matching criteria", output)

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_nonexistent_hog_function_id(self, mock_reload):
        """Test handling of nonexistent HogFunction ID."""

        out = StringIO()
        # Use a valid UUID format that doesn't exist
        nonexistent_uuid = "00000000-0000-0000-0000-000000000000"
        call_command("refresh_hog_functions", hog_function_id=nonexistent_uuid, stdout=out)

        assert mock_reload.call_count == 0

        output = out.getvalue()
        self.assertIn("Found 0 HogFunctions to process", output)
        self.assertIn("No HogFunctions found matching criteria", output)

    def _unstamped(
        self,
        inputs: dict,
        inputs_schema: list,
        encrypted_inputs: dict | None = None,
        mappings: list | None = None,
    ) -> HogFunction:
        with patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers"):
            fn = HogFunction.objects.create(
                team=self.team,
                name="Saved before stamping",
                type="destination",
                hog="return event",
                enabled=True,
                inputs_schema=inputs_schema,
                inputs=inputs,
                encrypted_inputs=encrypted_inputs,
                filters={"events": [{"id": "$pageview", "type": "events"}]},
                mappings=mappings,
            )
        # The model save stamps the filters. Strip it so the fixture is honestly pre-stamping.
        filters = {key: value for key, value in (fn.filters or {}).items() if key != "bytecode_contract"}
        HogFunction.objects.filter(pk=fn.pk).update(filters=filters)
        return HogFunction.objects.get(pk=fn.pk)

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_stamps_filters_and_every_hog_input_of_an_unstamped_destination(self, mock_reload):
        template = json.loads(json.dumps(generate_template_bytecode("{event.uuid}", set())))
        fn = self._unstamped(
            inputs={
                "url": {"value": "{event.uuid}", "bytecode": template},
                "body": {"value": {"id": "{event.uuid}"}, "bytecode": {"id": template}},
                "note": {"value": "{{ event.uuid }}", "templating": "liquid"},
                "method": {"value": "POST"},
                "email": {
                    "value": {"subject": "{event.uuid}", "design": {"html": "{nosuch.thing}"}},
                    "bytecode": {"subject": template},
                },
            },
            inputs_schema=[
                {"key": "url", "type": "string"},
                {"key": "body", "type": "json"},
                {"key": "note", "type": "string"},
                {"key": "method", "type": "string"},
                {"key": "email", "type": "email"},
                {"key": "token", "type": "string", "secret": True},
            ],
            encrypted_inputs={"token": {"value": "{event.uuid}", "bytecode": template}},
        )
        assert "bytecode_contract" not in (fn.filters or {})
        assert "bytecode_contract" not in (fn.inputs or {})["url"]

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), stdout=out)

        fn.refresh_from_db()
        filters = fn.filters or {}
        inputs = fn.inputs or {}
        encrypted_inputs = fn.encrypted_inputs or {}
        assert filters["bytecode_contract"] == RUNTIME_CONTRACT
        assert inputs["url"] == {
            "value": "{event.uuid}",
            "bytecode": template,
            "bytecode_contract": RUNTIME_CONTRACT,
            "bytecode_sig": ANY,
        }
        assert inputs["body"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert inputs["body"]["bytecode"] == {"id": template}
        # Secret templates are compiled the same way, and the value never leaves the process.
        assert encrypted_inputs["token"]["bytecode_contract"] == RUNTIME_CONTRACT
        # Liquid has no bytecode and a plain value compiles to nothing that could drift.
        assert inputs["note"] == {"value": "{{ event.uuid }}", "templating": "liquid"}
        assert inputs["method"] == {"value": "POST"}
        # The visual editor's design is not compiled, so a design the parser refuses costs no stamp.
        assert inputs["email"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert inputs["email"]["value"]["design"] == {"html": "{nosuch.thing}"}
        assert "Inputs stamped: 4" in out.getvalue()
        assert mock_reload.call_count == 1
        # The fixture's bytecode was stored without signatures. The refresh leaves none unsigned.
        assert unsigned_programs(fn) == 0
        assert "Functions with unsigned bytecode: 0" in out.getvalue()

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_saves_the_other_inputs_when_one_is_too_deep_to_sign(self, mock_reload):
        deep: Any = "{event.uuid}"
        for _ in range(600):
            deep = [deep]
        template = json.loads(json.dumps(generate_template_bytecode("{event.uuid}", set())))
        fn = self._unstamped(
            inputs={
                "url": {"value": "{event.uuid}", "bytecode": template},
                "deep": {"value": deep, "bytecode": ["_H", 1]},
            },
            inputs_schema=[{"key": "url", "type": "string"}, {"key": "deep", "type": "json"}],
        )

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), stdout=out)

        fn.refresh_from_db()
        inputs = fn.inputs or {}
        assert inputs["url"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert inputs["url"]["bytecode_sig"]
        assert "bytecode_sig" not in inputs["deep"]
        assert "Errors: 0" in out.getvalue(), out.getvalue()

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_keeps_every_secret_in_the_encrypted_store_and_out_of_the_plain_one(self, mock_reload):
        # The run rewrites both input stores and then saves, which re-splits them by schema. A secret
        # has to come back with its value intact and must never land in the plain column, whether it
        # holds a literal credential or a template the run recompiles.
        template = json.loads(json.dumps(generate_template_bytecode("{event.uuid}", set())))
        fn = self._unstamped(
            inputs={"url": {"value": "{event.uuid}", "bytecode": template}},
            inputs_schema=[
                {"key": "url", "type": "string"},
                {"key": "api_key", "type": "string", "secret": True},
                {"key": "token", "type": "string", "secret": True},
            ],
            encrypted_inputs={
                "api_key": {"value": "not-a-real-key", "order": 1},
                "token": {"value": "{event.uuid}", "bytecode": template},
            },
        )

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), stdout=out)

        fn.refresh_from_db()
        inputs = fn.inputs or {}
        encrypted_inputs = fn.encrypted_inputs or {}
        # A literal credential has no bytecode to recompile, so it comes back untouched.
        assert encrypted_inputs["api_key"] == {"value": "not-a-real-key", "order": 1}
        # A templated secret is recompiled and stamped, and keeps the value it was written with.
        assert encrypted_inputs["token"]["value"] == "{event.uuid}"
        assert encrypted_inputs["token"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert "api_key" not in inputs
        assert "token" not in inputs

    @parameterized.expand(
        [
            ("never_stamped", None, None, 0),
            ("stamped_by_this_runtime", RUNTIME_CONTRACT, None, 1),
            # A refusal can come from a runtime change. The stamp keeps those failures classed as drift.
            ("stamped_by_an_older_runtime", "older", "older", 0),
        ]
    )
    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_keeps_an_input_that_no_longer_compiles_and_drops_only_this_runtimes_stamp(
        self, _name, earlier_stamp, kept_stamp, unstamped, mock_reload
    ):
        # A template that today's guard refuses keeps running on its old bytecode. It must not keep or
        # get a stamp, or the runtime would read its failures as our change rather than the owner's.
        stale = ["_H", 1, 32, "thing", 32, "nosuch", 1, 2]
        good = json.loads(json.dumps(generate_template_bytecode("{event.uuid}", set())))
        fn = self._unstamped(
            inputs={
                "url": {"value": "{event.uuid}", "bytecode": good},
                "bad": {
                    "value": "{nosuch.thing}",
                    "bytecode": stale,
                    **({"bytecode_contract": earlier_stamp} if earlier_stamp else {}),
                },
            },
            inputs_schema=[{"key": "url", "type": "string"}, {"key": "bad", "type": "string"}],
        )

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), stdout=out)

        fn.refresh_from_db()
        inputs = fn.inputs or {}
        assert inputs["url"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert inputs["bad"] == {
            "value": "{nosuch.thing}",
            "bytecode": stale,
            **({"bytecode_contract": kept_stamp} if kept_stamp else {}),
        }
        assert (fn.filters or {})["bytecode_contract"] == RUNTIME_CONTRACT
        assert "Inputs stamped: 1" in out.getvalue()
        assert "Inputs skipped: 1" in out.getvalue()
        assert f"Inputs unstamped: {unstamped}" in out.getvalue()

    @parameterized.expand([("encrypted_input",), ("mapping_input",)])
    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_drops_the_stamp_from_a_refused_input_in_every_store(self, store, mock_reload):
        # The encrypted store and each mapping's inputs are written back apart from the plain store.
        refused = {"value": "{nosuch.thing}", "bytecode": ["_H", 1, 32, "thing", 32, "nosuch", 1, 2]}
        stamped = {**refused, "bytecode_contract": RUNTIME_CONTRACT}
        if store == "encrypted_input":
            fn = self._unstamped(
                inputs={},
                inputs_schema=[{"key": "bad", "type": "string", "secret": True}],
                encrypted_inputs={"bad": stamped},
            )
        else:
            fn = self._unstamped(
                inputs={},
                inputs_schema=[],
                mappings=[
                    {"name": "Refused", "inputs_schema": [{"key": "bad", "type": "string"}], "inputs": {"bad": stamped}}
                ],
            )

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), stdout=out)

        fn.refresh_from_db()
        if store == "encrypted_input":
            stored = (fn.encrypted_inputs or {})["bad"]
            assert "bad" not in (fn.inputs or {})
        else:
            stored = (fn.mappings or [])[0]["inputs"]["bad"]
        assert stored == refused
        assert "Inputs unstamped: 1" in out.getvalue()

    @parameterized.expand([("dry_run", True), ("real_run", False)])
    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_reports_filters_that_no_longer_compile(self, _name, dry_run, mock_reload):
        stale = ["_H", 1, 29]
        refused_filters = {"properties": [{"type": "hogql", "key": "nosuch.thing"}], "bytecode": stale}
        fn = self._unstamped(inputs={}, inputs_schema=[])
        HogFunction.objects.filter(pk=fn.pk).update(filters=refused_filters)

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), dry_run=dry_run, stdout=out)

        fn.refresh_from_db()
        filters = fn.filters or {}
        assert filters["bytecode"] == stale
        assert "bytecode_contract" not in filters
        assert "Filters stamped: 0" in out.getvalue()
        assert "Filters skipped: 1" in out.getvalue()
        # A count alone cannot be acted on: the run has to say which function to turn off.
        assert f"function {fn.id}" in out.getvalue()
        assert f"team {fn.team_id}" in out.getvalue()

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_stamps_the_inputs_and_filters_of_each_mapping(self, mock_reload):
        # On a mapped destination the runtime filters and builds inputs per mapping, and reads the
        # stamps there. A mapping filter the guard now refuses keeps its stored bytecode unstamped.
        template = json.loads(json.dumps(generate_template_bytecode("{event.uuid}", set())))
        stale = ["_H", 1, 29]
        refused_filters = {"properties": [{"type": "hogql", "key": "nosuch.thing"}], "bytecode": stale}
        fn = self._unstamped(
            inputs={},
            inputs_schema=[],
            mappings=[
                {
                    "name": "Pageviews",
                    "inputs_schema": [{"key": "url", "type": "string"}],
                    "inputs": {"url": {"value": "{event.uuid}", "bytecode": template}},
                    "filters": {"events": [{"id": "$pageview", "type": "events"}], "bytecode": stale},
                },
                {"name": "Refused", "filters": {**refused_filters, "bytecode_contract": RUNTIME_CONTRACT}},
                {"name": "Older", "filters": {**refused_filters, "bytecode_contract": "older"}},
            ],
        )

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), stdout=out)

        fn.refresh_from_db()
        pageviews, refused, older = fn.mappings or []
        assert pageviews["inputs"]["url"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert pageviews["filters"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert pageviews["filters"]["bytecode"] != stale
        assert refused["filters"] == refused_filters
        assert older["filters"] == {**refused_filters, "bytecode_contract": "older"}
        assert "Inputs stamped: 1" in out.getvalue()
        assert "Mapping filters stamped: 1" in out.getvalue()
        assert "Mapping filters skipped: 2" in out.getvalue()
        assert "Mapping filters unstamped: 1" in out.getvalue()

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_dry_run_reports_and_writes_nothing(self, mock_reload):
        template = json.loads(json.dumps(generate_template_bytecode("{event.uuid}", set())))
        fn = self._unstamped(
            inputs={"url": {"value": "{event.uuid}", "bytecode": template}},
            inputs_schema=[{"key": "url", "type": "string"}],
        )

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), dry_run=True, stdout=out)

        fn.refresh_from_db()
        assert "bytecode_contract" not in (fn.filters or {})
        assert "bytecode_contract" not in (fn.inputs or {})["url"]
        assert mock_reload.call_count == 0
        assert "Filters stamped: 1" in out.getvalue()
        assert "Inputs stamped: 1" in out.getvalue()
        assert "Dry run" in out.getvalue()
        # Stored before signing, so it counts as unsigned before the refresh.
        assert "Functions with unsigned bytecode before the refresh: 1" in out.getvalue()

    @parameterized.expand(
        [
            ("user code", "", "stable", True, False),
            ("a template that calls it", "let res := sendEmail(inputs.email)", "stable", True, True),
            ("an enabled function on a hidden template", "let res := sendEmail(inputs.email)", "hidden", True, False),
            ("a disabled function on a hidden template", "let res := sendEmail(inputs.email)", "hidden", False, True),
        ]
    )
    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_signs_code_with_reserved_functions_only_when_its_template_calls_them(
        self, _name, template_code, status, enabled, signed, mock_reload
    ):
        template_id = None
        if template_code:
            template_id = "template-reserved-test"
            HogFunctionTemplate.objects.create(
                template_id=template_id,
                name="Test",
                code=template_code,
                inputs_schema=[],
                type="destination",
                status=status,
            )
        fn = self._unstamped(inputs={}, inputs_schema=[])
        HogFunction.objects.filter(pk=fn.pk).update(
            hog="sendEmail(inputs.email)",
            bytecode=["_H", 1],
            bytecode_sig=None,
            template_id=template_id,
            enabled=enabled,
        )

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(fn.id), stdout=out)

        fn.refresh_from_db()
        assert verify_bytecode(self.team.id, fn.bytecode, fn.bytecode_sig) is signed
        warned = "Unsigned bytecode left" in out.getvalue() or "internal template, left unsigned" in out.getvalue()
        assert warned is not signed

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_keeps_a_deletion_made_while_the_refresh_runs(self, mock_reload):
        from products.cdp.backend.services import hog_function_refresh

        real_refresh_code = hog_function_refresh.refresh_code
        first: list[HogFunction] = []

        def delete_the_others_on_first_call(hog_function: HogFunction):
            if not first:
                first.append(hog_function)
                HogFunction.objects.filter(team__in=[self.team, self.team2], type="destination").exclude(
                    pk=hog_function.pk
                ).update(deleted=True)
            return real_refresh_code(hog_function)

        with patch.object(hog_function_refresh, "refresh_code", side_effect=delete_the_others_on_first_call):
            call_command("refresh_hog_functions", stdout=StringIO())

        others = HogFunction.objects.filter(team__in=[self.team, self.team2], type="destination").exclude(
            pk=first[0].pk
        )
        assert others.exists()
        assert not others.filter(deleted=False).exists()

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_refuses_to_save_without_a_signing_key(self, mock_reload):
        with override_settings(HOG_BYTECODE_SIGNING_KEYS=[]):
            with self.assertRaises(CommandError):
                call_command("refresh_hog_functions", hog_function_id=str(self.hog_function1.id), stdout=StringIO())
        assert mock_reload.call_count == 0

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_signs_every_template_version_and_keeps_its_sha(self, mock_reload):
        current = HogFunctionTemplate.objects.create(
            template_id="template-test", name="Test", code="return event", inputs_schema=[], type="destination"
        )
        # An older version stored under a sha the current hashing would no longer produce.
        older = HogFunctionTemplate.objects.create(
            template_id="template-test", name="Test", code="return 1", inputs_schema=[], type="destination"
        )
        HogFunctionTemplate.objects.filter(pk=older.pk).update(code="return event", sha="0ld5ha00")
        HogFunctionTemplate.objects.filter(pk__in=[current.pk, older.pk]).update(bytecode_sig=None)

        out = StringIO()
        call_command("refresh_hog_functions", hog_function_id=str(self.hog_function1.id), templates=True, stdout=out)

        rows = {t.pk: t for t in HogFunctionTemplate.objects.filter(template_id="template-test")}
        assert (rows[current.pk].sha, rows[older.pk].sha) == (current.sha, "0ld5ha00")
        for row in rows.values():
            assert verify_bytecode(TEMPLATE_SCOPE, row.bytecode, row.bytecode_sig)
        assert "templates left unsigned: 0" in out.getvalue()

    @patch("products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers")
    def test_leaves_a_template_unsigned_when_it_changes_during_the_refresh(self, mock_reload):
        template = HogFunctionTemplate.objects.create(
            template_id="template-test", name="Test", code="return event", inputs_schema=[], type="destination"
        )
        HogFunctionTemplate.objects.filter(pk=template.pk).update(bytecode_sig=None)
        compile_and_sign = HogFunctionTemplate.compile_and_sign_bytecode

        def sync_lands_mid_refresh(self_template: HogFunctionTemplate) -> None:
            compile_and_sign(self_template)
            HogFunctionTemplate.objects.filter(pk=self_template.pk).update(code="return 2", bytecode=["_H", 1, 33, 2])

        out = StringIO()
        with patch.object(HogFunctionTemplate, "compile_and_sign_bytecode", sync_lands_mid_refresh):
            call_command(
                "refresh_hog_functions", hog_function_id=str(self.hog_function1.id), templates=True, stdout=out
            )

        row = HogFunctionTemplate.objects.get(pk=template.pk)
        assert (row.code, row.bytecode, row.bytecode_sig) == ("return 2", ["_H", 1, 33, 2], None)
        assert "Template changed during the refresh" in out.getvalue()
