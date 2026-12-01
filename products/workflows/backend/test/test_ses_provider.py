from datetime import UTC, datetime
from itertools import count
from typing import Optional

import pytest
from unittest import TestCase
from unittest.mock import MagicMock, call, patch

from django.test import override_settings

import boto3
import dns.name
import dns.resolver
from botocore.exceptions import ClientError
from parameterized import parameterized

from products.workflows.backend.providers.ses import (
    ISP_IDENTITY_TOTAL,
    ISP_OTHER,
    METRIC_QUERY_BUDGET_SECONDS,
    SESProvider,
)
from products.workflows.backend.services.email_domain_dns import PublishedRecords, find_published_records
from products.workflows.backend.tests.fakes.fake_dns import FakeDnsZone
from products.workflows.backend.tests.fakes.faults import FaultInjector
from products.workflows.backend.tests.fakes.world import EmailDomainWorld

TEST_DOMAIN = "test.posthog.com"


class TestSESProvider(TestCase):
    boto3_client_patcher: Optional[patch] = None  # type: ignore
    mock_boto3_client: Optional[MagicMock] = None

    @classmethod
    def setUpClass(cls):
        patcher = patch("products.workflows.backend.providers.ses.boto3.client")
        cls.boto3_client_patcher = patcher
        cls.mock_boto3_client = patcher.start()
        cls.addClassCleanup(patcher.stop)

        spf_patcher = patch(
            "products.workflows.backend.providers.ses.find_published_records",
            return_value=PublishedRecords(records=frozenset()),
        )
        spf_patcher.start()
        cls.addClassCleanup(spf_patcher.stop)

        mock_client_instance = cls.mock_boto3_client.return_value
        mock_client_instance.list_identities.return_value = {"Identities": []}
        mock_client_instance.delete_identity.return_value = None
        mock_client_instance.get_identity_verification_attributes.return_value = {"VerificationAttributes": {}}
        mock_client_instance.get_identity_dkim_attributes.return_value = {"DkimAttributes": {}}
        mock_client_instance.verify_domain_identity.return_value = {"VerificationToken": "test-token-123"}
        mock_client_instance.verify_domain_dkim.return_value = {"DkimTokens": ["token1", "token2", "token3"]}
        mock_client_instance.get_caller_identity.return_value = {"Account": "123456789012"}

    def setUp(self):
        ses_provider = SESProvider()
        if TEST_DOMAIN in ses_provider.ses_client.list_identities()["Identities"]:
            ses_provider.delete_identity(TEST_DOMAIN)

    def test_init_with_valid_credentials(self):
        with override_settings(
            SES_ACCESS_KEY_ID="test_access_key",
            SES_SECRET_ACCESS_KEY="test_secret_key",
            SES_REGION="us-east-1",
            SES_ENDPOINT="",
        ):
            provider = SESProvider()
            assert provider.ses_client
            assert provider.ses_v2_client
            assert provider.sts_client

    @patch("products.workflows.backend.providers.ses.dns.resolver.Resolver")
    def test_create_email_domain_success(self, mock_resolver_cls):
        mock_resolver_cls.return_value.resolve.side_effect = dns.resolver.NXDOMAIN()
        provider = SESProvider()

        with (
            patch.object(provider, "ses_client") as mock_ses_client,
            patch.object(provider, "ses_v2_client") as mock_ses_v2_client,
        ):
            mock_ses_client.get_identity_verification_attributes.return_value = {
                "VerificationAttributes": {
                    TEST_DOMAIN: {
                        "VerificationStatus": "Success",
                        "VerificationToken": "test-token-123",
                    }
                }
            }

            mock_ses_client.get_identity_dkim_attributes.return_value = {
                "DkimAttributes": {TEST_DOMAIN: {"DkimVerificationStatus": "Success"}}
            }

            mock_ses_client.verify_domain_identity.return_value = {"VerificationToken": "test-token-123"}
            mock_ses_client.verify_domain_dkim.return_value = {"DkimTokens": ["token1", "token2", "token3"]}

            mock_ses_v2_client.create_tenant.return_value = {}
            mock_ses_v2_client.get_caller_identity.return_value = {"Account": "123456789012"}
            mock_ses_v2_client.create_tenant_resource_association.return_value = {}

            provider.create_email_domain(TEST_DOMAIN, mail_from_subdomain="mail", team_id=1)

            associated = {
                call.kwargs["ResourceArn"]
                for call in mock_ses_v2_client.create_tenant_resource_association.call_args_list
            }
            assert any(arn.endswith(f"identity/{TEST_DOMAIN}") for arn in associated)
            assert any(arn.endswith("configuration-set/posthog-messaging") for arn in associated)
            assert any(arn.endswith("configuration-set/posthog-messaging-untracked") for arn in associated)
            mock_ses_v2_client.put_email_identity_feedback_attributes.assert_called_with(
                EmailIdentity=TEST_DOMAIN, EmailForwardingEnabled=False
            )

            def fail_config_set_associations(TenantName: str, ResourceArn: str) -> dict:
                if "configuration-set" in ResourceArn:
                    raise ClientError({"Error": {"Code": "NotFoundException"}}, "CreateTenantResourceAssociation")
                return {}

            mock_ses_v2_client.create_tenant_resource_association.side_effect = fail_config_set_associations
            provider.create_email_domain(TEST_DOMAIN, mail_from_subdomain="mail", team_id=1)

            mock_ses_v2_client.put_email_identity_feedback_attributes.side_effect = ClientError(
                {"Error": {"Code": "TooManyRequestsException"}}, "PutEmailIdentityFeedbackAttributes"
            )
            provider.create_email_domain(TEST_DOMAIN, mail_from_subdomain="mail", team_id=1)

    @patch("products.workflows.backend.providers.ses.boto3.client")
    def test_create_email_domain_invalid_domain(self, mock_boto_client):
        mock_boto_client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
        with override_settings(
            SES_ACCESS_KEY_ID="test_access_key", SES_SECRET_ACCESS_KEY="test_secret_key", SES_REGION="us-east-1"
        ):
            provider = SESProvider()
            with pytest.raises(Exception, match="Please enter a valid domain"):
                provider.create_email_domain("invalid-domain", mail_from_subdomain="mail", team_id=1)

    @patch("products.workflows.backend.providers.ses.dns.resolver.Resolver")
    def test_verify_email_domain_initial_setup(self, mock_resolver_cls):
        mock_resolver_cls.return_value.resolve.side_effect = dns.resolver.NXDOMAIN()
        provider = SESProvider()

        with (
            patch.object(provider, "ses_client") as mock_ses_client,
        ):
            mock_ses_client.get_identity_verification_attributes.return_value = {
                "VerificationAttributes": {
                    TEST_DOMAIN: {
                        "VerificationStatus": "Pending",
                        "VerificationToken": "test-token-123",
                    }
                }
            }

            mock_ses_client.get_identity_dkim_attributes.return_value = {
                "DkimAttributes": {TEST_DOMAIN: {"DkimVerificationStatus": "Pending"}}
            }

            mock_ses_client.verify_domain_identity.return_value = {"VerificationToken": "test-token-123"}
            mock_ses_client.verify_domain_dkim.return_value = {"DkimTokens": ["token1", "token2", "token3"]}

            result = provider.verify_email_domain(TEST_DOMAIN, mail_from_subdomain="mail", team_id=1)

        assert result == {
            "status": "pending",
            "dnsRecords": [
                {
                    "type": "verification",
                    "recordType": "TXT",
                    "recordHostname": "_amazonses.test.posthog.com",
                    "recordValue": "test-token-123",
                    "status": "pending",
                },
                {
                    "type": "dkim",
                    "recordType": "CNAME",
                    "recordHostname": "token1._domainkey.test.posthog.com",
                    "recordValue": "token1.dkim.amazonses.com",
                    "status": "pending",
                },
                {
                    "type": "dkim",
                    "recordType": "CNAME",
                    "recordHostname": "token2._domainkey.test.posthog.com",
                    "recordValue": "token2.dkim.amazonses.com",
                    "status": "pending",
                },
                {
                    "type": "dkim",
                    "recordType": "CNAME",
                    "recordHostname": "token3._domainkey.test.posthog.com",
                    "recordValue": "token3.dkim.amazonses.com",
                    "status": "pending",
                },
                {
                    "type": "verification",
                    "recordType": "TXT",
                    "recordHostname": "@",
                    "recordValue": "v=spf1 include:amazonses.com ~all",
                    "status": "pending",
                },
                {
                    "recordHostname": "mail.test.posthog.com",
                    "recordType": "MX",
                    "recordValue": "feedback-smtp.us-east-1.amazonses.com",
                    "status": "pending",
                    "type": "mail_from",
                    "priority": 10,
                },
                {
                    "recordHostname": "mail.test.posthog.com",
                    "recordType": "TXT",
                    "recordValue": "v=spf1 include:amazonses.com ~all",
                    "status": "pending",
                    "type": "mail_from",
                },
                {
                    "type": "dmarc",
                    "recordType": "TXT",
                    "recordHostname": "_dmarc.test.posthog.com",
                    "recordValue": "v=DMARC1; p=none;",
                    "status": "pending",
                },
            ],
        }

    @patch("products.workflows.backend.providers.ses.is_cloud", return_value=True)
    def test_verify_email_domain_looks_up_no_records_for_an_out_of_band_domain(self, _mock_is_cloud):
        listed = "abc.oast.live"
        provider = SESProvider()
        dns_zone = FakeDnsZone(FaultInjector())
        dns_zone.add_zone("oast.live")
        dns_zone.publish_txt(f"_dmarc.{listed}", "v=DMARC1; p=none;")

        with (
            patch("products.workflows.backend.providers.ses.find_published_records", find_published_records),
            dns_zone.installed(),
            patch.object(provider.ses_client, "get_identity_verification_attributes") as mock_verif_attrs,
            patch.object(provider.ses_client, "get_identity_dkim_attributes") as mock_dkim_attrs,
            patch.object(provider.ses_client, "get_identity_mail_from_domain_attributes") as mock_mail_from_attrs,
        ):
            mock_verif_attrs.return_value = {"VerificationAttributes": {listed: {"VerificationStatus": "Success"}}}
            mock_dkim_attrs.return_value = {"DkimAttributes": {listed: {"DkimVerificationStatus": "Pending"}}}
            mock_mail_from_attrs.return_value = {
                "MailFromDomainAttributes": {listed: {"MailFromDomainStatus": "Success"}}
            }

            result = provider.verify_email_domain(listed, mail_from_subdomain="mail", team_id=1)

        assert dns_zone.queried_addresses == set()
        assert result["status"] == "pending"

    @parameterized.expand([("dmarc_published", ["v=DMARC1; p=none;"], "success"), ("dmarc_missing", [], "pending")])
    def test_verify_email_domain_status_follows_the_dmarc_record(self, _name, dmarc, expected_status):
        provider = SESProvider()
        dns_zone = FakeDnsZone(FaultInjector())
        dns_zone.add_zone(TEST_DOMAIN)
        if dmarc:
            dns_zone.publish_txt(f"_dmarc.{TEST_DOMAIN}", *dmarc)

        with (
            patch("products.workflows.backend.providers.ses.find_published_records", find_published_records),
            dns_zone.installed(),
            patch.object(provider.ses_client, "get_identity_verification_attributes") as mock_verif_attrs,
            patch.object(provider.ses_client, "get_identity_dkim_attributes") as mock_dkim_attrs,
            patch.object(provider.ses_client, "get_identity_mail_from_domain_attributes") as mock_mail_from_attrs,
            patch.object(provider.ses_v2_client, "list_resource_tenants") as mock_list_tenants,
        ):
            mock_verif_attrs.return_value = {
                "VerificationAttributes": {
                    TEST_DOMAIN: {
                        "VerificationStatus": "Success",
                        "VerificationToken": "test-token-123",
                    }
                }
            }
            mock_dkim_attrs.return_value = {"DkimAttributes": {TEST_DOMAIN: {"DkimVerificationStatus": "Success"}}}
            mock_mail_from_attrs.return_value = {
                "MailFromDomainAttributes": {TEST_DOMAIN: {"MailFromDomainStatus": "Success"}}
            }
            mock_list_tenants.return_value = {"ResourceTenants": [{"TenantName": "team-1"}]}

            result = provider.verify_email_domain(TEST_DOMAIN, mail_from_subdomain="mail", team_id=1)

            assert result["status"] == expected_status
            assert [record["status"] for record in result["dnsRecords"] if record["type"] == "dmarc"] == [
                expected_status
            ]

    @parameterized.expand(
        [
            ("set", {TEST_DOMAIN: {"MailFromDomain": f"bounces.{TEST_DOMAIN}"}}, "bounces"),
            ("nested", {TEST_DOMAIN: {"MailFromDomain": f"mail.out.{TEST_DOMAIN}"}}, "mail.out"),
            ("identity_without_mail_from", {TEST_DOMAIN: {}}, None),
            ("unknown_identity", {}, None),
            ("outside_domain", {TEST_DOMAIN: {"MailFromDomain": "bounces.other.example.com"}}, None),
        ]
    )
    def test_get_mail_from_subdomain(self, _name, attributes, expected):
        provider = SESProvider()
        with patch.object(provider.ses_client, "get_identity_mail_from_domain_attributes") as mock_mail_from_attrs:
            mock_mail_from_attrs.return_value = {"MailFromDomainAttributes": attributes}
            assert provider.get_mail_from_subdomain(TEST_DOMAIN) == expected

    @parameterized.expand(
        [
            ("all_missing", set()),
            ("partial_present", {"token2", "token3"}),
            ("all_present", {"token1", "token2", "token3"}),
        ]
    )
    def test_verify_dkim_partial_shows_per_record_status(self, _name, present_tokens):
        """When DKIM is not fully verified, individual CNAME lookups show which records are present."""
        provider = SESProvider()

        def resolve_side_effect(hostname, rdtype=None):
            for token in present_tokens:
                if rdtype == "CNAME" and f"{token}._domainkey" in hostname:
                    rdata = MagicMock()
                    rdata.target = dns.name.from_text(f"{token}.dkim.amazonses.com.")
                    return [rdata]
            raise dns.resolver.NXDOMAIN()

        with (
            patch.object(provider.ses_client, "get_identity_verification_attributes") as mock_verif,
            patch.object(provider.ses_client, "get_identity_dkim_attributes") as mock_dkim,
            patch.object(provider.ses_client, "get_identity_mail_from_domain_attributes") as mock_mail,
            patch("products.workflows.backend.providers.ses.dns.resolver.Resolver") as mock_resolver_cls,
        ):
            mock_resolver_cls.return_value.resolve.side_effect = resolve_side_effect
            mock_verif.return_value = {"VerificationAttributes": {TEST_DOMAIN: {"VerificationStatus": "Success"}}}
            mock_dkim.return_value = {"DkimAttributes": {TEST_DOMAIN: {"DkimVerificationStatus": "Failed"}}}
            mock_mail.return_value = {"MailFromDomainAttributes": {TEST_DOMAIN: {"MailFromDomainStatus": "Success"}}}

            result = provider.verify_email_domain(TEST_DOMAIN, mail_from_subdomain="mail", team_id=1)

        assert result["status"] == "failed"
        dkim_records = [r for r in result["dnsRecords"] if r["type"] == "dkim"]
        assert len(dkim_records) == 3
        statuses = {r["recordHostname"].split(".")[0]: r["status"] for r in dkim_records}
        for token in ("token1", "token2", "token3"):
            expected = "success" if token in present_tokens else "pending"
            assert statuses[token] == expected, f"{token}: expected {expected}, got {statuses[token]}"


class TestSESResponseShapeContract(TestCase):
    """Pin the response shapes we read from boto3 against the live SDK service model.

    Tests in this class deliberately do NOT use the class-level `boto3.client` patcher —
    the SDK introspection needs a real, unpatched client to read the actual operation shape.
    Mock-based unit tests can't catch a key rename (or a copy-paste typo) because the test
    mock and the production code can agree with each other and disagree with reality.
    Regression for #62844 — `_list_identity_tenants` previously read `Tenants` instead of the
    real `ResourceTenants` key, bricking the SES verify path for every customer.
    """

    @parameterized.expand(
        [
            (
                "list_resource_tenants_response_key",
                "ResourceTenants",
                lambda m: m.operation_model("ListResourceTenants").output_shape.members.keys(),
                "AWS SES v2 ListResourceTenants response no longer exposes `ResourceTenants`. "
                "Update _list_identity_tenants in products/workflows/backend/providers/ses.py.",
            ),
            (
                "resource_tenant_metadata_field",
                "TenantName",
                lambda m: m.shape_for("ResourceTenantMetadata").members.keys(),
                "AWS SES v2 ResourceTenantMetadata no longer exposes `TenantName`. "
                "Update _list_identity_tenants in products/workflows/backend/providers/ses.py.",
            ),
            (
                "get_account_enforcement_status",
                "EnforcementStatus",
                lambda m: m.operation_model("GetAccount").output_shape.members.keys(),
                "AWS SES v2 GetAccount response no longer exposes `EnforcementStatus`. "
                "Update get_account_enforcement_status in products/workflows/backend/providers/ses.py.",
            ),
            (
                "recommendation_resource_arn",
                "ResourceArn",
                lambda m: m.shape_for("Recommendation").members.keys(),
                "AWS SES v2 Recommendation no longer exposes `ResourceArn`. "
                "Update get_account_reputation_findings in products/workflows/backend/providers/ses.py.",
            ),
        ]
    )
    def test_sdk_shape_exposes_field(self, _name, expected_key, get_members, message):
        service_model = boto3.client("sesv2", region_name="us-east-1").meta.service_model
        assert expected_key in get_members(service_model), message

    def test_list_identity_tenants_parses_real_shape(self):
        provider = SESProvider()
        with (
            patch.object(provider.sts_client, "get_caller_identity", return_value={"Account": "123456789012"}),
            patch.object(provider.ses_v2_client, "list_resource_tenants") as mock_list,
        ):
            mock_list.return_value = {
                "ResourceTenants": [
                    {"TenantName": "team-1", "TenantId": "t1", "ResourceArn": "arn"},
                    {"TenantName": "team-2", "TenantId": "t2", "ResourceArn": "arn"},
                    {"TenantId": "t3", "ResourceArn": "arn"},
                ],
                "ResponseMetadata": {},
            }
            tenants = provider._list_identity_tenants("test.posthog.com")
        assert tenants == {"team-1", "team-2"}

    def test_delete_identity_removes_tenant_associations_first(self):
        provider = SESProvider()
        with (
            override_settings(SES_REGION="us-east-1"),
            patch.object(provider.sts_client, "get_caller_identity", return_value={"Account": "123456789012"}),
            patch.object(
                provider.ses_v2_client,
                "list_resource_tenants",
                return_value={"ResourceTenants": [{"TenantName": "team-1", "TenantId": "t1", "ResourceArn": "arn"}]},
            ),
            patch.object(provider.ses_v2_client, "delete_tenant_resource_association") as mock_delete_association,
            patch.object(provider.ses_client, "delete_identity") as mock_delete_identity,
        ):
            manager = MagicMock()
            manager.attach_mock(mock_delete_association, "delete_association")
            manager.attach_mock(mock_delete_identity, "delete_identity")

            provider.delete_identity(TEST_DOMAIN)

        arn = f"arn:aws:ses:us-east-1:123456789012:identity/{TEST_DOMAIN}"
        assert manager.mock_calls == [
            call.delete_association(TenantName="team-1", ResourceArn=arn),
            call.delete_identity(Identity=TEST_DOMAIN),
        ]


class TestGetTenantReputation(TestCase):
    TENANT_ARN = "arn:aws:ses:us-east-1:123456789012:tenant/team-1/abc"

    def setUp(self):
        patcher = patch("products.workflows.backend.providers.ses.boto3.client")
        mock_boto3_client = patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_client = mock_boto3_client.return_value
        self.provider = SESProvider()

    @staticmethod
    def _client_error(code: str) -> ClientError:
        return ClientError({"Error": {"Code": code}}, "GetTenant")

    def test_returns_none_when_the_tenant_does_not_exist(self):
        self.mock_client.get_tenant.side_effect = self._client_error("NotFoundException")
        assert self.provider.get_tenant_reputation(1) is None

    def test_returns_tenant_status_with_no_findings_when_the_reputation_entity_is_missing(self):
        self.mock_client.get_tenant.return_value = {
            "Tenant": {"TenantName": "team-1", "TenantArn": self.TENANT_ARN, "SendingStatus": "ENABLED"}
        }
        self.mock_client.get_reputation_entity.side_effect = self._client_error("NotFoundException")
        self.mock_client.list_recommendations.return_value = {"Recommendations": []}

        assert self.provider.get_tenant_reputation(1) == {
            "sending_status": "ENABLED",
            "reputation_impact": None,
            "findings": [],
        }

    def test_returns_aggregate_status_impact_and_paginated_findings(self):
        self.mock_client.get_tenant.return_value = {
            "Tenant": {"TenantName": "team-1", "TenantArn": self.TENANT_ARN, "SendingStatus": "ENABLED"}
        }
        self.mock_client.get_reputation_entity.return_value = {
            "ReputationEntity": {
                "ReputationImpact": "HIGH",
                "SendingStatusAggregate": "DISABLED",
            }
        }
        self.mock_client.list_recommendations.side_effect = [
            {
                "Recommendations": [
                    {"Type": "BOUNCE", "Impact": "HIGH", "Description": "Bounce rate too high", "Status": "OPEN"},
                    {"Type": "SPF", "Impact": "LOW", "Description": "Fixed already", "Status": "FIXED"},
                ],
                "NextToken": "page-2",
            },
            {"Recommendations": [{"Type": "DKIM", "Impact": "LOW", "Description": "Set up DKIM", "Status": "OPEN"}]},
        ]

        result = self.provider.get_tenant_reputation(1)

        assert result is not None
        assert result["sending_status"] == "DISABLED"
        assert result["reputation_impact"] == "HIGH"
        assert [(f["finding_type"], f["impact"], f["description"]) for f in result["findings"]] == [
            ("BOUNCE", "HIGH", "Bounce rate too high"),
            ("DKIM", "LOW", "Set up DKIM"),
        ]
        first_call, second_call = self.mock_client.list_recommendations.call_args_list
        assert first_call.kwargs["Filter"] == {"RESOURCE_ARN": self.TENANT_ARN}
        assert second_call.kwargs["NextToken"] == "page-2"


class TestGetAccountReputation(TestCase):
    def setUp(self):
        patcher = patch("products.workflows.backend.providers.ses.boto3.client")
        mock_boto3_client = patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_client = mock_boto3_client.return_value
        self.provider = SESProvider()

    def test_returns_open_findings_across_pages(self):
        self.mock_client.list_recommendations.side_effect = [
            {
                "Recommendations": [
                    {
                        "Type": "BOUNCE",
                        "Impact": "LOW",
                        "Status": "OPEN",
                        "ResourceArn": "arn:aws:ses:us-east-1:123:tenant/team-1/tn-abc",
                        "Description": "Bounce rate exceeded 10%",
                    },
                ],
                "NextToken": "page-2",
            },
            {
                "Recommendations": [
                    {
                        "Type": "DMARC",
                        "Impact": "HIGH",
                        "Status": "OPEN",
                        "ResourceArn": "arn:aws:ses:us-east-1:123:identity/customer.example.com",
                        "Description": "DMARC5",
                    },
                    {
                        "Type": "COMPLAINT",
                        "Impact": "HIGH",
                        "Status": "OPEN",
                        "ResourceArn": "arn:aws:ses:us-east-1:123:configuration-set/posthog-messaging",
                        "Description": "Complaint rate elevated",
                    },
                ]
            },
        ]

        findings = self.provider.get_account_reputation_findings()

        assert [(f["finding_type"], f["impact"], f["scope"]) for f in findings] == [
            ("BOUNCE", "LOW", "tenant"),
            ("DMARC", "HIGH", "identity"),
            ("COMPLAINT", "HIGH", "account"),
        ]
        first_call, second_call = self.mock_client.list_recommendations.call_args_list
        assert first_call.kwargs["Filter"] == {"STATUS": "OPEN"}
        assert first_call.kwargs["PageSize"] == 100
        assert second_call.kwargs["NextToken"] == "page-2"
        self.mock_client.get_account.assert_not_called()

    def test_missing_enforcement_status_fails_the_poll(self):
        self.mock_client.get_account.return_value = {}

        with pytest.raises(KeyError):
            self.provider.get_account_enforcement_status()


def _isp_of(query) -> str:
    return query["Dimensions"].get("ISP", ISP_IDENTITY_TOTAL)


class TestGetIdentityIspMetrics(TestCase):
    def setUp(self):
        patcher = patch("products.workflows.backend.providers.ses.boto3.client")
        mock_boto3_client = patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_client = mock_boto3_client.return_value
        self.provider = SESProvider()

    def _serve(self, values_by_subject: dict[tuple[str, str], int]) -> None:
        """Answer each batch from a {(isp, metric): value} table, defaulting anything absent to 0."""

        def respond(Queries):
            return {
                "Results": [
                    {
                        "Id": query["Id"],
                        "Timestamps": [datetime(2026, 8, 1, tzinfo=UTC)],
                        "Values": [values_by_subject.get((_isp_of(query), query["Metric"]), 0)],
                    }
                    for query in Queries
                ]
            }

        self.mock_client.batch_get_metric_data.side_effect = lambda Queries: respond(Queries)

    def _serve_series(self, values_by_subject: dict[tuple[str, str], dict[str, int]]) -> None:
        """Answer from a {(isp, metric): {date: value}} table, so a query spans several buckets."""

        def respond(Queries):
            results = []
            for query in Queries:
                buckets = values_by_subject.get((_isp_of(query), query["Metric"]), {})
                results.append(
                    {
                        "Id": query["Id"],
                        "Timestamps": [datetime.fromisoformat(date) for date in sorted(buckets)],
                        "Values": [buckets[date] for date in sorted(buckets)],
                    }
                )
            return {"Results": results}

        self.mock_client.batch_get_metric_data.side_effect = lambda Queries: respond(Queries)

    def test_counts_are_summed_across_domains(self):
        self._serve_series(
            {
                ("Gmail", "SEND"): {"2026-08-02": 50, "2026-08-01": 100},
                ("Gmail", "DELIVERY"): {"2026-08-02": 10, "2026-08-01": 95},
            }
        )

        rows = self.provider.get_identity_isp_metrics(
            [TEST_DOMAIN, "other.posthog.com"], window_days=30, isps=["Gmail"]
        )

        assert rows[0].emails_sent == 300
        assert rows[0].delivery_rate == 0.7

    def test_a_partial_query_failure_leaves_the_other_metrics_intact(self):
        def respond(Queries):
            return {
                "Results": [
                    {"Id": q["Id"], "Timestamps": [datetime(2026, 8, 1, tzinfo=UTC)], "Values": [100]}
                    for q in Queries
                    if q["Metric"] == "SEND"
                ],
                "Errors": [
                    {"Id": q["Id"], "Code": "ACCESS_DENIED", "Message": "denied"}
                    for q in Queries
                    if q["Metric"] != "SEND"
                ],
            }

        self.mock_client.batch_get_metric_data.side_effect = lambda Queries: respond(Queries)

        with self.assertLogs("products.workflows.backend.providers.ses", level="WARNING") as logs:
            rows = self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30, isps=["Gmail"])

        assert any("SES metric query failed" in line for line in logs.output)
        assert [row.isp for row in rows] == ["Gmail"]
        assert rows[0].emails_sent == 100
        assert rows[0].delivery_rate is None
        assert rows[0].bounce_rate is None
        assert rows[0].complaint_rate is None
        assert rows[0].transient_bounce_rate is None
        assert set(rows[0].unavailable) == {"delivery", "bounce", "transient_bounce", "complaint"}

    def test_a_provider_ses_rejects_does_not_take_its_batch_mates_with_it(self):
        def respond(Queries):
            if any(_isp_of(query) == "Mail.ru" for query in Queries):
                raise ClientError({"Error": {"Code": "BadRequestException"}}, "BatchGetMetricData")
            return {
                "Results": [
                    {"Id": query["Id"], "Timestamps": [datetime(2026, 8, 1, tzinfo=UTC)], "Values": [100]}
                    for query in Queries
                ]
            }

        self.mock_client.batch_get_metric_data.side_effect = lambda Queries: respond(Queries)

        with self.assertLogs("products.workflows.backend.providers.ses", level="WARNING") as logs:
            rows = self.provider.get_identity_isp_metrics(
                [TEST_DOMAIN], window_days=30, isps=["Gmail", "Mail.ru", "Yahoo"]
            )

        assert any("SES rejected a metric query" in line for line in logs.output)
        assert [row.isp for row in rows] == ["Gmail", "Yahoo"]

    @parameterized.expand(
        [
            ("reporting_provider", 40, 4, 0.1),
            ("provider_without_a_feedback_loop", 0, 0, None),
        ]
    )
    def test_complaint_rate_is_measured_against_delivery_complaint(
        self, _name: str, delivery_complaint: int, complaints: int, expected: Optional[float]
    ):
        self._serve(
            {
                ("Gmail", "SEND"): 100,
                ("Gmail", "DELIVERY"): 95,
                ("Gmail", "DELIVERY_COMPLAINT"): delivery_complaint,
                ("Gmail", "COMPLAINT"): complaints,
            }
        )

        rows = self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30, isps=["Gmail"])

        assert [row.complaint_rate for row in rows] == [expected]
        assert [row.complaint_base for row in rows] == [delivery_complaint]

    def test_soft_rejections_are_reported_apart_from_permanent_bounces(self):
        self._serve(
            {
                ("Icloud", "SEND"): 100,
                ("Icloud", "DELIVERY"): 92,
                ("Icloud", "PERMANENT_BOUNCE"): 1,
                ("Icloud", "TRANSIENT_BOUNCE"): 7,
            }
        )

        rows = self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30, isps=["Icloud"])

        assert rows[0].bounce_rate == 0.01
        assert rows[0].transient_bounce_rate == 0.07

    def test_counts_are_summed_across_the_projects_sending_domains(self):
        self._serve({("Gmail", "SEND"): 50, ("Gmail", "DELIVERY"): 40, ("Gmail", "PERMANENT_BOUNCE"): 5})

        rows = self.provider.get_identity_isp_metrics(
            [TEST_DOMAIN, "other.posthog.com"], window_days=30, isps=["Gmail"]
        )

        assert len(rows) == 1
        assert rows[0].emails_sent == 100
        assert rows[0].delivery_rate == 0.8
        assert rows[0].bounce_rate == 0.1

    def test_queries_are_batched_within_the_ses_ten_query_limit(self):
        self._serve({("Gmail", "SEND"): 1, ("Yahoo", "SEND"): 1, ("Outlook", "SEND"): 1})

        self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30, isps=["Gmail", "Yahoo", "Outlook"])

        batches = [kwargs["Queries"] for _, kwargs in self.mock_client.batch_get_metric_data.call_args_list]
        assert [len(batch) for batch in batches] == [10, 10, 4]
        sent = {(_isp_of(query), query["Metric"]) for batch in batches for query in batch}
        assert len(sent) == 24

    def test_the_domain_cap_keeps_the_domains_that_actually_sent(self):
        def respond(Queries):
            results = []
            for query in Queries:
                dimensions = query["Dimensions"]
                if "ISP" not in dimensions:
                    volume = 500 if dimensions["EMAIL_IDENTITY"] == "busy.test" else 0
                else:
                    volume = 10
                results.append(
                    {"Id": query["Id"], "Timestamps": [datetime(2026, 8, 1, tzinfo=UTC)], "Values": [volume]}
                )
            return {"Results": results, "Errors": []}

        self.mock_client.batch_get_metric_data.side_effect = lambda Queries: respond(Queries)

        self.provider.get_identity_isp_metrics(
            ["quiet-a.test", "quiet-b.test", "busy.test"], window_days=30, isps=["Gmail"], max_domains=1
        )

        per_provider = [
            query["Dimensions"]["EMAIL_IDENTITY"]
            for _, kwargs in self.mock_client.batch_get_metric_data.call_args_list
            for query in kwargs["Queries"]
            if "ISP" in query["Dimensions"]
        ]
        assert set(per_provider) == {"busy.test"}

    def test_slow_ses_cannot_hold_the_request_past_the_budget(self):
        clock = iter(count(start=0.0, step=6.0))

        def respond(Queries):
            return {
                "Results": [
                    {"Id": query["Id"], "Timestamps": [datetime(2026, 8, 1, tzinfo=UTC)], "Values": [10]}
                    for query in Queries
                ],
                "Errors": [],
            }

        self.mock_client.batch_get_metric_data.side_effect = lambda Queries: respond(Queries)
        with patch("products.workflows.backend.providers.ses.monotonic", lambda: next(clock)):
            with pytest.raises(TimeoutError):
                self.provider.get_identity_isp_metrics(
                    ["a.test", "b.test"], window_days=30, isps=["Gmail", "Yahoo", "Outlook"]
                )

        elapsed = 6.0 * self.mock_client.batch_get_metric_data.call_count
        assert elapsed <= METRIC_QUERY_BUDGET_SECONDS

    def test_ranking_that_runs_out_of_budget_keeps_the_first_domains(self):
        clock = iter(count(start=0.0, step=8.0))
        self.mock_client.batch_get_metric_data.side_effect = lambda Queries: {
            "Results": [
                {"Id": query["Id"], "Timestamps": [datetime(2026, 8, 1, tzinfo=UTC)], "Values": [10]}
                for query in Queries
            ],
            "Errors": [],
        }
        domains = [f"d{index}.test" for index in range(11)]

        with patch("products.workflows.backend.providers.ses.monotonic", lambda: next(clock)):
            with pytest.raises(TimeoutError):
                self.provider.get_identity_isp_metrics(domains, window_days=30, isps=["Gmail"], max_domains=2)

        ranking_calls = [
            kwargs
            for _, kwargs in self.mock_client.batch_get_metric_data.call_args_list
            if all("ISP" not in query["Dimensions"] for query in kwargs["Queries"])
        ]
        assert len(ranking_calls) == 1

    def test_providers_that_received_nothing_are_omitted(self):
        self._serve({("Gmail", "SEND"): 10, ("Gmail", "DELIVERY"): 10})

        rows = self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30, isps=["Gmail", "Yahoo"])

        assert [row.isp for row in rows] == ["Gmail"]

    def test_volume_no_named_provider_accounts_for_is_reported(self):
        self._serve(
            {
                (ISP_IDENTITY_TOTAL, "SEND"): 108,
                (ISP_IDENTITY_TOTAL, "DELIVERY"): 100,
                ("Gmail", "SEND"): 16,
                ("Gmail", "DELIVERY"): 16,
            }
        )

        rows = self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30, isps=["Gmail"])

        assert [(row.isp, row.emails_sent) for row in rows] == [(ISP_OTHER, 92), ("Gmail", 16)]
        assert rows[0].delivery_rate == pytest.approx(84 / 92)

    def test_yandex_and_mail_ru_get_their_own_rows_by_default(self):
        self._serve(
            {
                (ISP_IDENTITY_TOTAL, "SEND"): 100,
                ("Gmail", "SEND"): 50,
                ("Yandex", "SEND"): 30,
                ("MailRu", "SEND"): 15,
            }
        )

        rows = self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30)

        assert [(row.isp, row.emails_sent) for row in rows] == [
            ("Gmail", 50),
            ("Yandex", 30),
            ("MailRu", 15),
            (ISP_OTHER, 5),
        ]

    def test_no_remainder_row_when_a_named_provider_did_not_answer(self):
        def respond(Queries):
            return {
                "Results": [
                    {"Id": q["Id"], "Timestamps": [datetime(2026, 8, 1, tzinfo=UTC)], "Values": [108]}
                    for q in Queries
                    if _isp_of(q) == ISP_IDENTITY_TOTAL
                ],
                "Errors": [{"Id": q["Id"], "Code": "X", "Message": "y"} for q in Queries if _isp_of(q) == "Gmail"],
            }

        self.mock_client.batch_get_metric_data.side_effect = lambda Queries: respond(Queries)

        with self.assertLogs("products.workflows.backend.providers.ses", level="WARNING"):
            rows = self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30, isps=["Gmail"])

        assert [row.isp for row in rows] == []

    def test_busiest_provider_is_reported_first(self):
        self._serve({("Gmail", "SEND"): 10, ("Yahoo", "SEND"): 90})

        rows = self.provider.get_identity_isp_metrics([TEST_DOMAIN], window_days=30, isps=["Gmail", "Yahoo"])

        assert [row.isp for row in rows] == ["Yahoo", "Gmail"]


class TestVerifyEmailDomainApexSpf(TestCase):
    @parameterized.expand(
        [
            (
                "merged_into_one_record",
                ("v=spf1 include:_spf.google.com include:amazonses.com ~all", "site-verification=abc"),
                "success",
            ),
            (
                "split_across_two_records",
                ("v=spf1 include:_spf.google.com ~all", "v=spf1 include:amazonses.com ~all"),
                "pending",
            ),
        ]
    )
    def test_apex_spf_status_follows_the_published_spf(
        self, _name: str, spf_values: tuple[str, ...], expected_status: str
    ) -> None:
        domain = "mail.example.com"
        world = EmailDomainWorld()
        world.dns.add_zone("example.com", nameservers={"ns1.example-dns.net": "34.120.0.1"})
        world.ses.add_identity(domain, verification_token="token")
        world.dns.publish_txt(f"_amazonses.{domain}", "token")
        world.dns.publish_txt(domain, *spf_values)

        with world.installed():
            result = SESProvider().verify_email_domain(domain, mail_from_subdomain="feedback", team_id=1)

        [apex_spf] = [record for record in result["dnsRecords"] if record["recordHostname"] == "@"]
        assert apex_spf["status"] == expected_status
