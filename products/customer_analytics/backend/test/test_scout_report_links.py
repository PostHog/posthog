from uuid import uuid4

from posthog.test.base import BaseTest

from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from parameterized import parameterized
from pydantic import JsonValue

from posthog.models import Team
from posthog.scout_report_extensions import InvalidReportPublicationContext, get_report_publication_handler

from products.customer_analytics.backend.models import Account, AccountScoutReportLink
from products.signals.backend.facade.testing import create_scout_report_for_test


class TestAccountScoutReportLinks(BaseTest):
    def test_registered_handler_links_each_account_once(self) -> None:
        first = Account.objects.for_team(self.team.id).create(team=self.team, name="Cedar")
        second = Account.objects.for_team(self.team.id).create(team=self.team, name="Juniper")
        report_id = create_scout_report_for_test(team_id=self.team.id, title="Usage shifted")
        published_at = timezone.now()
        context: dict[str, JsonValue] = {"account_ids": [str(first.id), str(second.id), str(first.id)]}
        handler = get_report_publication_handler({"kind": "customer_analytics.account_links", "data": context})

        handler(self.team.id, report_id, published_at, context)

        links = AccountScoutReportLink.objects.for_team(self.team.id).filter(report_id=report_id)
        assert set(links.values_list("account_id", "published_at")) == {
            (first.id, published_at),
            (second.id, published_at),
        }
        first.delete()
        assert list(links.values_list("account_id", flat=True)) == [second.id]

        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM signals_signalreport WHERE id = %s", [report_id])
        assert not links.exists()

    def test_database_rejects_link_to_missing_report(self) -> None:
        account = Account.objects.for_team(self.team.id).create(team=self.team, name="Cedar")

        with self.assertRaises(IntegrityError), transaction.atomic():
            AccountScoutReportLink.objects.for_team(self.team.id).create(
                team=self.team, account=account, report_id=uuid4(), published_at=timezone.now()
            )

    @parameterized.expand([("invalid",), ("unknown",), ("foreign",), ("oversized",)])
    def test_handler_rejects_all_links_if_one_id_is_invalid(self, case: str) -> None:
        account = Account.objects.for_team(self.team.id).create(team=self.team, name="Cedar")
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        foreign = Account.objects.for_team(other_team.id).create(team=other_team, name="Juniper")
        ids = {
            "invalid": ["not-a-uuid"],
            "unknown": [str(uuid4())],
            "foreign": [str(foreign.id)],
            "oversized": [str(account.id)] * 10,
        }
        context: dict[str, JsonValue] = {"account_ids": [str(account.id), *ids[case]]}
        handler = get_report_publication_handler({"kind": "customer_analytics.account_links", "data": context})

        with self.assertRaises(InvalidReportPublicationContext):
            handler(self.team.id, uuid4(), timezone.now(), context)

        assert not AccountScoutReportLink.objects.for_team(self.team.id).exists()
