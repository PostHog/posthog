from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.helpers.url_scrubbing import scrub_url_for_logs

LONG_UNICODE_URL = "https://example.com/" + "日本語-ünïcödé/" * 200 + "?q=caf%C3%A9&lang=日本"


class TestScrubUrlForLogs(SimpleTestCase):
    @parameterized.expand(
        [
            ("user_info", "https://user:hunter2@example.com/a?b=1", "https://example.com/a?b=1"),
            ("user_only", "https://user@example.com/a", "https://example.com/a"),
            ("scheme_relative_user_info", "//user:pw@example.com/x", "//example.com/x"),
            ("leading_whitespace_user_info", " \nhttps://user:pw@example.com/x", " \nhttps://example.com/x"),
            ("unparseable_with_at", "http://user:p@ss@[::1/path", "http://[::1/path"),
            ("triple_slash_user_info", "https:///user:pw@example.com/a", "https:///example.com/a"),
            ("backslash_user_info", "https:\\\\user:pw@example.com\\a", "https:\\\\example.com\\a"),
            ("backslash_at_in_path_kept", "https://example.com\\@me", "https://example.com\\@me"),
            ("slash_in_password", "postgres://u:ab/cd@example.com/db", "postgres://example.com/db"),
            ("question_mark_in_password", "redis://:pa?ss@example.com", "redis://example.com"),
            ("hash_in_password", "redis://:pa#ss@example.com/0", "redis://example.com/0"),
            ("empty_port_before_delimiter", "redis://:?fake@example.com/0", "redis://example.com/0"),
            ("file_path_at_kept", "file:///build@cache/report.log", "file:///build@cache/report.log"),
            (
                "at_in_fragment_after_bad_port",
                "https://example.com:bad/a#note@fragment.example.com/raw",
                "https://example.com:bad/a",
            ),
            ("mailto_kept", "mailto:someone@example.com", "mailto:someone@example.com"),
            ("at_in_path_kept", "https://example.com/users/@me", "https://example.com/users/@me"),
            ("fragment_dropped", "https://example.com/a?b=1#access_token=abc", "https://example.com/a?b=1"),
            ("token", "https://example.com/?Token=abc", "https://example.com/?Token=[REDACTED]"),
            ("api_key", "https://example.com/?API_KEY=abc", "https://example.com/?API_KEY=[REDACTED]"),
            (
                "personal_api_key",
                "https://example.com/?personal_api_key=abc",
                "https://example.com/?personal_api_key=[REDACTED]",
            ),
            (
                "oauth_tokens",
                "https://example.com/cb?Access_Token=a&refresh_token=b&ID_TOKEN=c",
                "https://example.com/cb?Access_Token=[REDACTED]&refresh_token=[REDACTED]&ID_TOKEN=[REDACTED]",
            ),
            (
                "secrets_and_passwords",
                "https://example.com/?client_secret=a&Secret=b&password=c&PASSWD=d",
                "https://example.com/?client_secret=[REDACTED]&Secret=[REDACTED]&password=[REDACTED]&PASSWD=[REDACTED]",
            ),
            (
                "credential_name_suffixes",
                "https://example.com/?payment_intent_client_secret=a&csrf-token=b&x_api_key=c&x-api-key=d&event=$feature_flag_called",
                "https://example.com/?payment_intent_client_secret=[REDACTED]&csrf-token=[REDACTED]&x_api_key=[REDACTED]&x-api-key=[REDACTED]&event=$feature_flag_called",
            ),
            (
                "code_and_signature",
                "https://example.com/cb?Code=a&state=s&signature=b",
                "https://example.com/cb?Code=[REDACTED]&state=s&signature=[REDACTED]",
            ),
            (
                "s3_presigned",
                "https://bucket.example.com/k?X-Amz-Credential=a%2Fb&X-Amz-Expires=60&X-Amz-Security-Token=t&X-Amz-Signature=s",
                "https://bucket.example.com/k?X-Amz-Credential=[REDACTED]&X-Amz-Expires=60&X-Amz-Security-Token=[REDACTED]&X-Amz-Signature=[REDACTED]",
            ),
            ("encoded_param_name", "https://example.com/?api%5Fkey=abc", "https://example.com/?api%5Fkey=[REDACTED]"),
            (
                "control_chars_in_param_name",
                "https://example.com/?to\tken=a&b=1",
                "https://example.com/?to\tken=[REDACTED]&b=1",
            ),
            (
                "unrelated_params_kept_in_order",
                "https://example.com/p?z=1&utm_source=x&a=%20b&flag&tokenize=y",
                "https://example.com/p?z=1&utm_source=x&a=%20b&flag&tokenize=y",
            ),
            (
                "public_key_kept",
                "https://example.com/?project=phc_fakePublicKey123",
                "https://example.com/?project=phc_fakePublicKey123",
            ),
            (
                "api_key_variants",
                "https://example.com/?Key=a&apikey=b&API-KEY=c&appid=d&auth=e&auth_token=f",
                "https://example.com/?Key=[REDACTED]&apikey=[REDACTED]&API-KEY=[REDACTED]&appid=[REDACTED]&auth=[REDACTED]&auth_token=[REDACTED]",
            ),
            (
                "oauth_exchange_params",
                "https://example.com/t?code_verifier=a&client_assertion=b&subject_token=c&actor_token=d&id_token_hint=e",
                "https://example.com/t?code_verifier=[REDACTED]&client_assertion=[REDACTED]&subject_token=[REDACTED]&actor_token=[REDACTED]&id_token_hint=[REDACTED]",
            ),
            (
                "azure_and_gcs_signed",
                "https://store.example.com/b?sv=1&sig=a&X-Goog-Credential=b&X-Goog-Signature=c",
                "https://store.example.com/b?sv=1&sig=[REDACTED]&X-Goog-Credential=[REDACTED]&X-Goog-Signature=[REDACTED]",
            ),
            (
                "secret_key_in_path",
                "https://example.com/keys/phx_fakeSecret123/x",
                "https://example.com/keys/[REDACTED]/x",
            ),
            (
                "secret_key_shapes",
                "https://example.com/?a=phs_fake1&b=pha_fake2&c=phr_fake3&d=phh_fake4&e=phe_fake5",
                "https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]&e=[REDACTED]",
            ),
            ("bearer", "https://example.com/?h=Bearer%20fake.jwt-token", "https://example.com/?h=[REDACTED]"),
            ("bearer_with_space", "Bearer fake.jwt-token sent", "[REDACTED] sent"),
            (
                "bearer_lowercase",
                "https://example.com/?h=bearer%20fake.jwt-token",
                "https://example.com/?h=[REDACTED]",
            ),
            (
                "bearer_encoded_token",
                "https://example.com/?h=Bearer%20fake%2Ejwt%2Dtoken&x=1",
                "https://example.com/?h=[REDACTED]&x=1",
            ),
            (
                "encoded_token_body",
                "https://example.com/?a=phx_fake%31secret&b=1",
                "https://example.com/?a=[REDACTED]&b=1",
            ),
            ("bearer_with_slash", "Bearer fake/token+x= sent", "[REDACTED] sent"),
            (
                "secret_after_encoded_delimiter",
                "https://example.com/?next=%2Fkeys%2Fphx_fakeSecret123",
                "https://example.com/?next=%2Fkeys%2F[REDACTED]",
            ),
            (
                "secret_with_encoded_separator",
                "https://example.com/keys/phx%5FfakeSecret123/x",
                "https://example.com/keys/[REDACTED]/x",
            ),
            (
                "anthropic_and_openai_keys",
                "https://example.com/?a=sk-ant-fake_key-1&b=sk-fakeFakeFakeFake1234",
                "https://example.com/?a=[REDACTED]&b=[REDACTED]",
            ),
            ("short_sk_kept", "https://example.com/?a=sk-short", "https://example.com/?a=sk-short"),
            (
                "github_tokens",
                "https://example.com/?a=ghp_fake1&b=gho_fake2&c=ghu_fake3&d=ghs_fake4&e=ghr_fake5&f=github_pat_fake_6",
                "https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]&e=[REDACTED]&f=[REDACTED]",
            ),
            (
                "slack_tokens",
                "https://example.com/?a=xoxb-fake-1&b=xoxp-fake-2&c=xoxa-fake-3",
                "https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]",
            ),
            (
                "shapes_inside_words_kept",
                "https://example.com/graphs_total/task-0123456789abcdef0123",
                "https://example.com/graphs_total/task-0123456789abcdef0123",
            ),
            ("long_unicode_path", LONG_UNICODE_URL, LONG_UNICODE_URL),
            ("none", None, ""),
            ("non_str", 42, "42"),
            ("not_a_url", "plain text", "plain text"),
        ]
    )
    def test_scrubs(self, _name: str, value: object, expected: str) -> None:
        assert scrub_url_for_logs(value) == expected

    def test_never_raises_on_an_unprintable_value(self) -> None:
        class Unprintable:
            def __str__(self) -> str:
                raise RuntimeError("no")

        assert scrub_url_for_logs(Unprintable()) == ""
