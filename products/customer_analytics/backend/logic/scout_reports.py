from datetime import datetime
from uuid import UUID

from django.db.models import Q

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from posthog.scout_report_extensions import InvalidReportPublicationContext, list_visible_report_cards

from products.customer_analytics.backend.facade.contracts import AccountScoutReport, AccountScoutReportPage
from products.customer_analytics.backend.models import Account, AccountScoutReportLink

REPORT_LINK_BATCH_SIZE = 100


class AccountLinkPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_ids: list[UUID] = Field(min_length=1, max_length=10)


def create_account_scout_report_links(
    team_id: int, report_id: UUID, created_at: datetime, data: dict[str, JsonValue]
) -> None:
    try:
        account_ids = set(AccountLinkPayload.model_validate(data).account_ids)
    except ValidationError as error:
        raise InvalidReportPublicationContext("Provide between 1 and 10 account UUIDs.") from error

    accounts = set(Account.objects.for_team(team_id).filter(id__in=account_ids).values_list("id", flat=True))
    if accounts != account_ids:
        raise InvalidReportPublicationContext("Each account must exist in the report's project.")
    AccountScoutReportLink.objects.for_team(team_id).bulk_create(
        [
            AccountScoutReportLink(team_id=team_id, account_id=account_id, report_id=report_id, published_at=created_at)
            for account_id in sorted(account_ids)
        ]
    )


def get_account_scout_report_page(
    team_id: int, account_id: str, *, limit: int, before: tuple[datetime, UUID] | None
) -> AccountScoutReportPage:
    links = (
        AccountScoutReportLink.objects.for_team(team_id)
        .filter(account_id=account_id)
        .order_by("-published_at", "-report_id")
    )
    results: list[AccountScoutReport] = []
    next_before: tuple[datetime, UUID] | None = None
    while True:
        page_links = links
        if before is not None:
            published_at, report_id = before
            page_links = page_links.filter(
                Q(published_at__lt=published_at) | Q(published_at=published_at, report_id__lt=report_id)
            )
        rows = list(page_links.values_list("published_at", "report_id")[:REPORT_LINK_BATCH_SIZE])
        if not rows:
            break
        reports = {
            report.id: report
            for report in list_visible_report_cards(team_id=team_id, report_ids=[report_id for _, report_id in rows])
        }
        for published_at, report_id in rows:
            report = reports.get(report_id)
            if report is None:
                continue
            if len(results) == limit:
                return AccountScoutReportPage(results=results, next_before=next_before)
            results.append(
                AccountScoutReport(
                    id=report.id, title=report.title, scout_name=report.scout_name, created_at=published_at
                )
            )
            next_before = (published_at, report_id)
        if len(rows) < REPORT_LINK_BATCH_SIZE:
            break
        before = rows[-1]
    return AccountScoutReportPage(results=results, next_before=None)
