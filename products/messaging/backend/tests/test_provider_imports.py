from collections.abc import Iterator
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.db import IntegrityError, connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from products.messaging.backend.models.email_hard_bounce import GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
from products.messaging.backend.models.message_category import MessageCategory, MessageCategoryType
from products.messaging.backend.models.message_preferences import (
    ALL_MESSAGE_PREFERENCE_CATEGORY_ID,
    MessageRecipientPreference,
)
from products.messaging.backend.models.message_suppression import MessageSuppression, SuppressionSource
from products.messaging.backend.models.provider_import_run import ProviderImportRun
from products.messaging.backend.provider_imports import runs
from products.messaging.backend.provider_imports.base import (
    ImportContext,
    ImportPage,
    ImportProviderUnavailable,
    ImportSettingChoice,
    ImportSettingSpec,
    ImportTooLarge,
    SavedPage,
    StepCheckpoint,
)
from products.messaging.backend.provider_imports.resend import ResendImportProvider
from products.messaging.backend.services import imported_data
from products.messaging.backend.services.customerio_client import CustomerIOAPIError
from products.messaging.backend.services.imported_data import ImportedCategory, ImportedSuppression
from products.messaging.backend.services.suppression import remove_suppressions

SERVICE = "products.messaging.backend.services.customerio_import_service"


@patch(f"{SERVICE}.SUPPRESSION_PAGE_DELAY_SECONDS", 0)
@patch(f"{SERVICE}.SUPPRESSION_PAGE_SIZE", 2)
@patch("products.messaging.backend.provider_imports.runs.start_provider_import_workflow")
@patch(f"{SERVICE}.CustomerIOClient")
class TestProviderImportRuns(BaseTest):
    pages = {
        ("bounces", 0): [{"email": "a@example.com"}, {"email": "b@example.com"}],
        ("bounces", 2): [{"email": "c@example.com"}],
        ("spam_reports", 0): [{"email": "d@example.com"}],
    }

    def _start(self, steps: list[str]) -> ProviderImportRun:
        return runs.start_run(self.team.id, "customerio", steps, "app-key", self.user.id)

    def _suppressed(self) -> set[str]:
        return set(MessageSuppression.objects.for_team(self.team.id).values_list("identifier", flat=True))

    def test_suppressions_step_resumes_from_the_last_saved_page_and_does_not_rerun_once_completed(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        failures = {("bounces", 2): CustomerIOAPIError("Customer.io API error", status_code=503)}

        def get_suppressions(suppression_type: str, limit: int, offset: int) -> list[dict]:
            if error := failures.pop((suppression_type, offset), None):
                raise error
            return self.pages.get((suppression_type, offset), [])

        mock_client = mock_client_class.return_value
        mock_client.get_suppressions.side_effect = get_suppressions
        run = self._start(["suppressions"])

        with self.assertRaises(ImportProviderUnavailable):
            runs.run_step(self.team.id, run.id, "suppressions", attempt=1)

        run.refresh_from_db()
        assert run.status == "running"
        assert run.progress["suppressions"]["checkpoint"] == {"suppression_type": "bounces", "offset": 2}
        assert run.progress["suppressions"]["last_error"] == "Customer.io returned HTTP 503."

        mock_client.get_suppressions.reset_mock()
        runs.run_step(self.team.id, run.id, "suppressions", attempt=2)

        assert [(call.args[0], call.kwargs["offset"]) for call in mock_client.get_suppressions.call_args_list] == [
            ("bounces", 2),
            ("invalid_emails", 0),
            ("spam_reports", 0),
        ]
        run.refresh_from_db()
        assert run.progress["suppressions"] == {
            "status": "completed",
            "processed": 4,
            "imported": 4,
            "warnings": [],
            "last_error": None,
            "checkpoint": None,
            "attempt": 2,
        }
        assert self._suppressed() == {"a@example.com", "b@example.com", "c@example.com", "d@example.com"}

        mock_client.get_suppressions.reset_mock()
        runs.run_step(self.team.id, run.id, "suppressions", attempt=3)

        mock_client.get_suppressions.assert_not_called()

    @parameterized.expand([("bounce", "a@example.com", True), ("spam_report", "d@example.com", False)])
    def test_only_bounce_suppressions_are_imported_as_hard_bounces(
        self,
        mock_client_class: MagicMock,
        _start_workflow: MagicMock,
        _name: str,
        identifier: str,
        hard_bounced: bool,
    ) -> None:
        mock_client_class.return_value.get_suppressions.side_effect = lambda suppression_type, limit, offset: (
            self.pages.get((suppression_type, offset), [])
        )
        run = self._start(["suppressions"])
        runs.run_step(self.team.id, run.id, "suppressions", attempt=1)

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier=identifier)
        assert (row.hard_bounced_at is not None) is hard_bounced

    def test_an_older_attempt_stops_without_writing_once_a_newer_attempt_takes_over(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        run = self._start(["suppressions"])
        newer_attempt_started = False

        def get_suppressions(suppression_type: str, limit: int, offset: int) -> list[dict]:
            nonlocal newer_attempt_started
            if (suppression_type, offset) == ("bounces", 2) and not newer_attempt_started:
                newer_attempt_started = True
                runs.run_step(self.team.id, run.id, "suppressions", attempt=2)
            return self.pages.get((suppression_type, offset), [])

        mock_client_class.return_value.get_suppressions.side_effect = get_suppressions

        with self.assertRaises(runs.StaleImportAttempt):
            runs.run_step(self.team.id, run.id, "suppressions", attempt=1)

        run.refresh_from_db()
        assert run.progress["suppressions"]["attempt"] == 2
        assert run.progress["suppressions"]["status"] == "completed"
        assert run.progress["suppressions"]["processed"] == 4
        assert self._suppressed() == {"a@example.com", "b@example.com", "c@example.com", "d@example.com"}

    def test_an_attempt_stops_without_writing_once_its_run_closes(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        run = self._start(["suppressions"])

        def get_suppressions(suppression_type: str, limit: int, offset: int) -> list[dict]:
            if (suppression_type, offset) == ("bounces", 2):
                runs.finish_run(self.team.id, run.id)
            return self.pages.get((suppression_type, offset), [])

        mock_client_class.return_value.get_suppressions.side_effect = get_suppressions

        with self.assertRaises(runs.ImportRunClosed):
            runs.run_step(self.team.id, run.id, "suppressions", attempt=1)

        run.refresh_from_db()
        assert run.status == "failed"
        assert run.progress["suppressions"]["checkpoint"] == {"suppression_type": "bounces", "offset": 2}
        assert self._suppressed() == {"a@example.com", "b@example.com"}

    def test_opt_outs_step_completes_when_customerio_repeats_an_email(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        mock_client_class.return_value.get_globally_unsubscribed_customers.return_value = {
            "identifiers": [
                {"id": "1", "email": "shared@example.com"},
                {"id": "2", "email": "shared@example.com"},
                {"id": "3", "email": "other@example.com"},
            ],
            "next": "",
        }
        run = self._start(["opt_outs"])

        runs.run_step(self.team.id, run.id, "opt_outs", attempt=1)

        run.refresh_from_db()
        assert run.progress["opt_outs"]["status"] == "completed"
        assert run.progress["opt_outs"]["imported"] == 2
        assert set(
            MessageRecipientPreference.objects.filter(team_id=self.team.id).values_list("identifier", flat=True)
        ) == {"shared@example.com", "other@example.com"}

    def test_opt_outs_merge_into_a_preference_saved_while_the_import_runs(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        mock_client_class.return_value.get_globally_unsubscribed_customers.return_value = {
            "identifiers": [{"id": "1", "email": "raced@example.com"}],
            "next": "",
        }
        MessageRecipientPreference.objects.create(
            team_id=self.team.id, identifier="raced@example.com", preferences={"category-1": "OPTED_OUT"}
        )
        run = self._start(["opt_outs"])
        read_existing = MessageRecipientPreference.objects.filter
        reads = 0

        def miss_the_first_read(*args: object, **kwargs: object) -> object:
            nonlocal reads
            reads += 1
            return MessageRecipientPreference.objects.none() if reads == 1 else read_existing(*args, **kwargs)

        with patch.object(MessageRecipientPreference.objects, "filter", side_effect=miss_the_first_read):
            with self.assertRaises(IntegrityError):
                runs.run_step(self.team.id, run.id, "opt_outs", attempt=1)
            runs.run_step(self.team.id, run.id, "opt_outs", attempt=2)

        run.refresh_from_db()
        assert run.progress["opt_outs"]["status"] == "completed"
        preference = MessageRecipientPreference.objects.get(team_id=self.team.id, identifier="raced@example.com")
        assert preference.preferences == {
            "category-1": "OPTED_OUT",
            ALL_MESSAGE_PREFERENCE_CATEGORY_ID: "OPTED_OUT",
        }

    def test_category_warnings_never_carry_raw_exception_text(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        mock_client_class.return_value.get_subscription_topics.return_value = [
            {"id": 1, "identifier": "topic_1", "name": "Newsletter"},
            {"id": 2, "identifier": "topic_2", "name": "Product updates", "subscribed_by_default": False},
        ]
        run = self._start(["categories"])

        with patch(
            f"{SERVICE}.MessageCategory.objects.get_or_create",
            side_effect=IntegrityError("Key (key)=(internal-detail) already exists."),
        ):
            runs.run_step(self.team.id, run.id, "categories", attempt=1)

        run.refresh_from_db()
        warnings = run.progress["categories"]["warnings"]
        assert warnings[0] == "2 subscription topics couldn't be imported. Run the import again to retry them."
        assert "internal-detail" not in str(warnings)

    def test_warns_about_topics_people_are_not_in_by_default(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        mock_client_class.return_value.get_subscription_topics.return_value = [
            {"id": 1, "identifier": "topic_1", "name": "Newsletter", "subscribed_by_default": True},
            {"id": 2, "identifier": "topic_2", "name": "Partner news", "subscribed_by_default": False},
        ]
        run = self._start(["categories"])

        runs.run_step(self.team.id, run.id, "categories", attempt=1)

        run.refresh_from_db()
        (warning,) = run.progress["categories"]["warnings"]
        assert "Partner news" in warning
        assert "Newsletter" not in warning

    @parameterized.expand(
        [
            ("provider_error", "get_suppressions", CustomerIOAPIError("error for a@example.com", status_code=503)),
            ("database_error", "save", IntegrityError("Key (identifier)=(a@example.com) already exists.")),
        ]
    )
    def test_step_errors_shown_to_users_never_carry_raw_exception_text(
        self,
        mock_client_class: MagicMock,
        _start_workflow: MagicMock,
        _name: str,
        failing_call: str,
        error: Exception,
    ) -> None:
        mock_client = mock_client_class.return_value
        mock_client.get_suppressions.side_effect = lambda suppression_type, limit, offset: [{"email": "a@example.com"}]
        if failing_call == "get_suppressions":
            mock_client.get_suppressions.side_effect = error
        run = self._start(["suppressions"])

        with (
            patch(f"{SERVICE}.CustomerIOImportService.save_suppression_page", side_effect=error),
            self.assertRaises(Exception),
        ):
            runs.run_step(self.team.id, run.id, "suppressions", attempt=1)

        run.refresh_from_db()
        assert run.progress["suppressions"]["last_error"] is not None
        assert "a@example.com" not in run.progress["suppressions"]["last_error"]

    def test_steps_of_a_run_whose_workflow_failed_to_start_import_nothing(
        self, mock_client_class: MagicMock, start_workflow: MagicMock
    ) -> None:
        start_workflow.side_effect = RuntimeError("Temporal did not answer")
        with self.assertRaises(RuntimeError):
            self._start(["suppressions"])
        run = ProviderImportRun.objects.for_team(self.team.id).get()

        with self.assertRaises(runs.ImportRunClosed):
            runs.run_step(self.team.id, run.id, "suppressions", attempt=1)

        mock_client_class.return_value.get_suppressions.assert_not_called()
        assert ProviderImportRun.objects.for_team(self.team.id).filter(status="failed").count() == 1

    @parameterized.expand(
        [
            ("every_step_completed", ["completed", "completed"], "completed", ["completed", "completed"], None),
            ("a_step_still_running", ["completed", "running"], "failed", ["completed", "failed"], "StepNotFinished"),
            ("a_step_never_started", ["pending", "completed"], "failed", ["failed", "completed"], "StepNotFinished"),
        ]
    )
    def test_finish_sets_the_run_status_from_its_steps_once(
        self,
        mock_client_class: MagicMock,
        _start_workflow: MagicMock,
        _name: str,
        step_statuses: list[str],
        expected_run_status: str,
        expected_step_statuses: list[str],
        error_class: str | None,
    ) -> None:
        run = self._start(["suppressions", "opt_outs"])
        for step, step_status in zip(run.steps, step_statuses):
            run.progress[step]["status"] = step_status
        run.progress["suppressions"].update(processed=6, imported=3, counts={"failed": 1, "already_present": 2})
        run.save()

        with patch("products.messaging.backend.provider_imports.runs.report_user_action") as report:
            runs.finish_run(self.team.id, run.id)
            runs.finish_run(self.team.id, run.id)

        run.refresh_from_db()
        assert run.status == expected_run_status
        assert [run.progress[step]["status"] for step in run.steps] == expected_step_statuses
        assert run.finished_at is not None
        [(user, event, properties)] = [call.args for call in report.call_args_list]
        assert (user, event) == (self.user, "workflows import run")
        assert properties["stage"] == expected_run_status
        assert properties.get("error_class") == error_class
        assert properties["counts"]["suppressions"] == {"imported": 3, "skipped": 2, "failed": 1}
        assert properties["failed_steps"] == [
            step for step, status in zip(run.steps, expected_step_statuses) if status != "completed"
        ]
        assert {key: value for key, value in properties.items() if key.startswith("suppressions_")} == {
            "suppressions_status": expected_step_statuses[0],
            "suppressions_processed": 6,
            "suppressions_imported": 3,
            "suppressions_skipped": 2,
            "suppressions_failed": 1,
            "suppressions_already_present": 2,
        }
        assert report.call_args.kwargs["organization"] == self.organization

    @time_machine.travel("2026-03-02T12:00:00Z", tick=False)
    def test_reading_an_expired_run_fails_it_and_its_unfinished_steps(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        run = self._start(["suppressions"])
        ProviderImportRun.objects.for_team(self.team.id).filter(id=run.id).update(
            created_at=timezone.now() - runs.STALE_RUN_AGE - timedelta(minutes=1)
        )

        expired = runs.get_run(self.team.id, run.id)

        assert expired is not None
        assert expired.status == "failed"
        assert expired.progress["suppressions"]["status"] == "failed"


class TestOptOutCarrying(BaseTest):
    def test_a_long_address_list_is_looked_up_and_written_in_parts(self) -> None:
        addresses = [f"Person{i}@example.com" for i in range(5)]
        MessageRecipientPreference.objects.bulk_create(
            MessageRecipientPreference(
                team_id=self.team.id, identifier=address.lower(), preferences={"$all": "OPTED_OUT"}
            )
            for address in addresses
        )

        with patch.object(imported_data, "LOOKUP_CHUNK_SIZE", 2), CaptureQueriesContext(connection) as queries:
            carried = imported_data.carry_opt_outs(self.team.id, addresses, created_by_id=None)

        assert carried == 5
        # Postgres refuses a query with more than 65,535 values, so no single query may name the whole list.
        assert max(query["sql"].lower().count("@example.com") for query in queries.captured_queries) <= 4
        stored = MessageRecipientPreference.objects.filter(team_id=self.team.id, identifier__in=addresses)
        assert stored.count() == 5


class TestSuppressionImport(BaseTest):
    @parameterized.expand(
        [
            ("new_address", None, SuppressionSource.COMPLAINT),
            ("added_by_hand", SuppressionSource.MANUAL, SuppressionSource.MANUAL),
            # A copy of a global hold goes when the hold lapses, so the imported record replaces it.
            ("copied_from_the_global_list", SuppressionSource.BOUNCE, SuppressionSource.COMPLAINT),
        ]
    )
    def test_a_record_that_blocks_transactional_email_blocks_it_and_keeps_the_rows_reason(
        self, name: str, existing: SuppressionSource | None, source: SuppressionSource
    ) -> None:
        if existing is not None:
            MessageSuppression.objects.for_team(self.team.id).create(
                team_id=self.team.id,
                identifier="a@example.com",
                source=existing,
                reason="Kept",
                suppressed=True,
                hard_bounced_at=timezone.now() if name == "copied_from_the_global_list" else None,
                last_bounce_diagnostic=GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
                if name == "copied_from_the_global_list"
                else None,
            )
        record = ImportedSuppression(
            identifier="a@example.com",
            source=SuppressionSource.COMPLAINT,
            reason="Imported complaint",
            blocks_transactional=True,
        )

        imported_data.import_suppressions(self.team.id, [record], created_by_id=None)

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="a@example.com")
        assert (row.source, row.hard_bounced_at is not None) == (source, True)
        assert row.reason == ("Kept" if existing == SuppressionSource.MANUAL else "Imported complaint")
        # A copy of the global list is released when that hold ends, so it becomes the team's own block.
        assert row.last_bounce_diagnostic != GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC

    def test_a_row_written_while_the_import_saves_still_gets_the_block(self) -> None:
        real_now = timezone.now

        def soft_bounce_arrives() -> Any:
            # The send path records a soft bounce after the import read the rows and before it inserts its own.
            rows = MessageSuppression.objects.for_team(self.team.id)
            if not rows.filter(identifier="a@example.com").exists():
                rows.create(
                    team=self.team, identifier="a@example.com", source=SuppressionSource.BOUNCE, suppressed=False
                )
            return real_now()

        record = ImportedSuppression(
            identifier="a@example.com",
            source=SuppressionSource.COMPLAINT,
            reason="Imported complaint",
            blocks_transactional=True,
        )
        with patch.object(imported_data, "timezone", SimpleNamespace(now=soft_bounce_arrives)):
            imported_data.import_suppressions(self.team.id, [record], created_by_id=None)

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="a@example.com")
        assert (row.suppressed, row.source, row.hard_bounced_at is not None) == (
            True,
            SuppressionSource.COMPLAINT,
            True,
        )

    @parameterized.expand(
        [
            ("no_time_given", None, False, 1),
            ("blocked_before_the_removal", timedelta(days=-1), False, 1),
            ("blocked_after_the_removal", timedelta(days=1), True, 0),
        ]
    )
    def test_an_address_removed_in_posthog_comes_back_only_for_a_newer_block(
        self, _name: str, blocked_since_removal: timedelta | None, suppressed: bool, kept_removed: int
    ) -> None:
        removed_at = timezone.now() - timedelta(days=7)
        MessageSuppression.objects.for_team(self.team.id).create(
            team=self.team, identifier="a@example.com", source=SuppressionSource.MANUAL, suppressed=True
        )
        with time_machine.travel(removed_at, tick=False):
            remove_suppressions(self.team.id, ["a@example.com"], confirm_complaints=False)
        record = ImportedSuppression(
            identifier="a@example.com",
            source=SuppressionSource.BOUNCE,
            reason="Imported bounce",
            suppressed_at=None if blocked_since_removal is None else removed_at + blocked_since_removal,
        )

        result = imported_data.import_suppressions(self.team.id, [record], created_by_id=None)

        row = MessageSuppression.objects.for_team(self.team.id).get(identifier="a@example.com")
        assert (row.suppressed, row.deleted, row.hard_bounced_at is not None) == (
            suppressed,
            not suppressed,
            suppressed,
        )
        assert (result.total_added, result.kept_removed) == (int(suppressed), kept_removed)


class TestStoredContentLimit(BaseTest):
    def _run_step(self, run: ProviderImportRun, attempt: int) -> None:
        def save(n: int) -> SavedPage:
            MessageSuppression.objects.for_team(self.team.id).create(team=self.team, identifier=f"{n}@example.com")
            return SavedPage(imported=1, stored_bytes=100)

        def run_step(step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
            start = int(checkpoint["offset"]) if checkpoint else 0
            for n in range(start, 3):
                yield ImportPage(processed=1, save=partial(save, n), checkpoint={"offset": n + 1} if n < 2 else None)

        provider = SimpleNamespace(run_step=run_step, steps=(), image_source=None)
        with patch.object(runs, "get_provider", return_value=provider):
            runs.run_step(self.team.id, run.id, "templates", attempt=attempt)

    @parameterized.expand([("rows", 2, 10_000), ("bytes", 10_000, 250)])
    def test_a_step_stops_before_the_page_that_stores_more_than_one_import_takes(
        self, _name: str, max_rows: int, max_bytes: int
    ) -> None:
        run = ProviderImportRun.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            provider="customerio",
            steps=["templates"],
            created_by_id=self.user.id,
            progress={"templates": runs._new_step_progress()},
        )

        with patch.object(runs, "MAX_STORED_ROWS", max_rows), patch.object(runs, "MAX_STORED_BYTES", max_bytes):
            with self.assertRaises(ImportTooLarge):
                self._run_step(run, attempt=1)
            with self.assertRaises(ImportTooLarge):
                self._run_step(run, attempt=2)

        run.refresh_from_db()
        assert set(MessageSuppression.objects.for_team(self.team.id).values_list("identifier", flat=True)) == {
            "0@example.com",
            "1@example.com",
        }
        assert run.progress["templates"]["checkpoint"] == {"offset": 2, "stored_rows": 2, "stored_bytes": 200}
        assert run.progress["templates"]["last_error"] == runs.STORED_TOO_MUCH_MESSAGE


class TestCategoryImport(BaseTest):
    def _category(self, name: str, **fields: object) -> MessageCategory:
        return MessageCategory.objects.create(team_id=self.team.id, key=f"own_{uuid4().hex}", name=name, **fields)

    @parameterized.expand(
        [
            ("live_with_other_case_and_spacing", {}, "reused"),
            ("transactional", {"category_type": MessageCategoryType.TRANSACTIONAL}, "created"),
            ("deleted", {"deleted": True}, "created"),
        ]
    )
    def test_a_second_tool_follows_the_existing_category_with_its_name(
        self, _name: str, fields: dict, outcome: str
    ) -> None:
        existing = self._category("Weekly  digest ", **fields)

        first = imported_data.import_categories(
            self.team.id, [ImportedCategory(key="toola_digest", name="weekly digest")], created_by_id=None
        )
        with CaptureQueriesContext(connection) as queries:
            second = imported_data.import_categories(
                self.team.id, [ImportedCategory(key="toolb_digest", name="Weekly Digest")], created_by_id=None
            )

        # A run reads one page at a time, so a page that creates nothing must not wait on the team's import lock.
        assert not any("pg_advisory_xact_lock" in query["sql"] for query in queries.captured_queries)
        live = MessageCategory.objects.filter(team_id=self.team.id, deleted=False, category_type="marketing")
        assert live.count() == 1
        expected_id = str(existing.id) if outcome == "reused" else str(live.get().id)
        assert first.ids_by_key == {"toola_digest": expected_id}
        assert second.ids_by_key == {"toolb_digest": expected_id}
        assert (first.created, first.matched) == ((0, 1) if outcome == "reused" else (1, 0))
        assert (second.created, second.matched) == (0, 1)

    @parameterized.expand([("nothing_else_has_the_name", False), ("another_category_has_the_name", True)])
    def test_two_categories_with_one_name_in_the_same_tool_stay_separate(self, _name: str, other_exists: bool) -> None:
        if other_exists:
            self._category("Other")

        first = imported_data.import_categories(
            self.team.id,
            [ImportedCategory(key="toola_list_1", name="Other"), ImportedCategory(key="toola_list_2", name="other")],
            created_by_id=None,
        )
        second = imported_data.import_categories(
            self.team.id,
            [ImportedCategory(key="toola_list_3", name="OTHER")],
            created_by_id=None,
            saved_matches=first.matches,
        )

        ids = [*first.ids_by_key.values(), *second.ids_by_key.values()]
        assert len(set(ids)) == 3
        assert first.matched + second.matched == (1 if other_exists else 0)

    def test_a_category_another_writer_inserts_first_leaves_no_id_pointing_at_nothing(self) -> None:
        imported = [ImportedCategory(key="toola_launch", name="Launch news")]
        manager = type(MessageCategory.objects)
        original = manager.bulk_create
        theirs: list[MessageCategory] = []

        def insert_first(self_: Any, objs: list, **kwargs: Any) -> list:
            if self_.model is MessageCategory:
                theirs.append(MessageCategory.objects.create(team_id=self.team.id, key="toola_launch", name="Launches"))
            return original(self_, objs, **kwargs)

        with patch.object(manager, "bulk_create", autospec=True, side_effect=insert_first):
            result = imported_data.import_categories(self.team.id, imported, created_by_id=None)

        assert result.ids_by_key == {"toola_launch": str(theirs[0].id)}
        assert result.created == 0


REGION = ImportSettingSpec(
    key="region",
    label="Region",
    help="",
    choices=(ImportSettingChoice(value="us", label="US"), ImportSettingChoice(value="eu", label="EU")),
)


class TestImportSettings(SimpleTestCase):
    @parameterized.expand(
        [
            ("missing_without_default", {}, "Choose a value for Region"),
            ("not_a_choice", {"region": "mars"}, "mars isn't a valid value for Region"),
            ("unknown", {"region": "us", "color": "red"}, "no setting named color"),
        ]
    )
    def test_settings_are_checked_before_the_key_goes_anywhere(self, _name: str, settings: dict, message: str) -> None:
        with (
            patch.object(ResendImportProvider, "settings", (REGION,)),
            patch.object(ResendImportProvider, "check_credentials") as check_credentials,
            self.assertRaisesRegex(runs.InvalidImportSettings, message),
        ):
            runs.start_run(1, "resend", ["suppressions"], "key", None, settings)
        check_credentials.assert_not_called()
