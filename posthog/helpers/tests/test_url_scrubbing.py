import re
import json
from collections import OrderedDict
from datetime import date
from typing import NamedTuple, NoReturn
from urllib.parse import quote, urlsplit

from django.http import QueryDict
from django.test import SimpleTestCase
from django.utils.datastructures import MultiValueDict

import structlog
from hypothesis import (
    given,
    settings as hypothesis_settings,
    strategies as st,
)
from parameterized import parameterized

from posthog.helpers.url_scrubbing import (
    REDACTED,
    scrub_log_event,
    scrub_log_text,
    scrub_rendered_log,
    scrub_url_for_logs,
)

SAFE_WORDS = [
    "Function",
    "completed",
    "in",
    "12ms.",
    "Event:",
    "token",
    "tokens",
    "key",
    "secret",
    "Bearer header",
    "Bearer authentication-required",
    "risk-assessment-weekly",
    "ghost_user",
    "phase_2",
    "phc_fakePublicKey123",
    "someone@example.com",
    '{"status":200,"ok":true}',
    "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b",
    "2026-12-01T12:00:00.000Z",
    "/app/posthog/api/utils.py:12",
    "KeyError:",
    "'url'",
    "café",
    "日本語",
    "🦔",
    "a=1&b=2",
    "%20",
    "user:name",
    "\\n",
    '"quoted"',
]
SAFE_PARAM_NAMES = ["page", "event", "utm_source", "q", "limit", "id", "distinct_id", "tokenize", "keys"]
ALNUM = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", min_size=1, max_size=8)
SAFE_URL = st.builds(
    lambda scheme, host, port, path, params: (
        f"{scheme}://{host}.example.com{port}{''.join('/' + p for p in path)}"
        + (f"?{'&'.join(f'{name}={value}' for name, value in params)}" if params else "")
    ),
    st.sampled_from(["http", "https", "ws", "wss", "postgres", "redis"]),
    ALNUM,
    st.one_of(st.just(""), st.integers(min_value=0, max_value=65535).map(lambda port: f":{port}")),
    st.lists(ALNUM, max_size=3),
    st.lists(st.tuples(st.sampled_from(SAFE_PARAM_NAMES), ALNUM), max_size=3),
)
SAFE_TEXT = st.builds(
    lambda parts, separator: separator.join(parts),
    st.lists(st.one_of(st.sampled_from(SAFE_WORDS), SAFE_URL), min_size=1, max_size=12),
    st.sampled_from([" ", ", ", "\n", "'", " | "]),
)
CREDENTIAL_URLS = [
    "https://user:hunter2@example.com/a",
    "https://example.com/cb?code=fake&state=s",
    "https://example.com/?personal_api_key=phx_fakeSecret123&event=signup",
    "rediss://:fake@example.com:6379/0",
]
CHAOS_ALPHABET = "abcdefxyzABCDEXYZ0123456789 :/?&=#@%._-+'\"[]{}()<>\n\t"
UNSAFE_NOISE = re.compile(r"(?i):[/\\]{2}|ph[sxarhe]_|gh[pousr]_|github_pat_|sk-|xox[bpa]-|bearer[\s+%]")

LONG_UNICODE_URL = "https://example.com/" + "日本語-ünïcödé/" * 200 + "?q=caf%C3%A9&lang=日本"


class _ClientWithUrlInStr:
    def __init__(self, url: str) -> None:
        self.url = url

    def __str__(self) -> str:
        return f"client for {self.url}"

    def __repr__(self) -> str:
        return "_ClientWithUrlInStr()"


class _RecordWithOwnSerializer:
    def __init__(self, url: str, structured: object = ...) -> None:
        self.url = url
        self.structured = structured
        self.reads = 0

    def __repr__(self) -> str:
        return f"_RecordWithOwnSerializer(url={self.url!r}, private='hidden')"

    def __structlog__(self) -> object:
        self.reads += 1
        return {"url": self.url, "page": self.reads} if self.structured is ... else self.structured


class _RecordWithFailingSerializer:
    def __init__(self, url: str) -> None:
        self.url = url

    def __repr__(self) -> str:
        return f"_RecordWithFailingSerializer(url={self.url!r})"

    def __structlog__(self) -> NoReturn:
        raise AttributeError("no serializer")


class _Result(NamedTuple):
    status: int
    url: str


class _LazyQuery:
    def __init__(self, url: str) -> None:
        self.url = url
        self.reads = 0

    def __repr__(self) -> str:
        self.reads += 1
        return f"<_LazyQuery read {self.reads} of {self.url}>"


class _UnreadableMapping(dict):
    def items(self) -> NoReturn:
        raise RuntimeError("unreadable")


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
            (
                "port_like_password_before_a_backslash",
                "https://user:123\\abc@example.com/a?page=2",
                "https://example.com/a?page=2",
            ),
            (
                "host_and_port_before_a_backslash_kept",
                "https://docs.example.com:443\\team@book.example/guide",
                "https://docs.example.com:443\\team@book.example/guide",
            ),
            ("slash_in_password", "postgres://u:ab/cd@example.com/db", "postgres://example.com/db"),
            ("question_mark_in_password", "rediss://:pa?ss@example.com", "rediss://example.com"),
            ("hash_in_password", "rediss://:pa#ss@example.com/0", "rediss://example.com/0"),
            (
                "nested_user_info_in_query",
                "https://proxy.example.com/?url=https://user:pw@db.example.com/x",
                "https://proxy.example.com/?url=https://db.example.com/x",
            ),
            (
                "nested_query_in_param",
                "https://example.com/?next=https://example.org/?token=demo",
                "https://example.com/?next=https://example.org/?token=[REDACTED]",
            ),
            (
                "tab_in_port_kept",
                "https://example.com:8\t0/p?email=person@example.org&token=demo",
                "https://example.com:8\t0/p?email=person@example.org&token=[REDACTED]",
            ),
            ("empty_port_before_delimiter", "rediss://:?fake@example.com/0", "rediss://example.com/0"),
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
            (
                "bearer",
                "https://example.com/?h=Bearer%20fake.jwt-token-1",
                "https://example.com/?h=[REDACTED]",
            ),
            ("bearer_with_space", "Bearer fake.jwt-token-1 sent", "[REDACTED] sent"),
            (
                "bearer_lowercase",
                "https://example.com/?h=bearer%20fake.jwt-token-1",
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
            ("bearer_with_slash", "Bearer fake/token+x=1 sent", "[REDACTED] sent"),
            (
                "invalid_port_then_at_in_a_query_flag",
                "https://example.com:bad?contact@host&token=fake",
                "https://example.com:bad?contact@host&token=[REDACTED]",
            ),
            ("equals_in_a_safe_value_kept", "https://example.com/?q=code=python", "https://example.com/?q=code=python"),
            (
                "lone_surrogate_in_encoded_url",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2F\ud800%3Fcode%3Dfake",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2F%ED%A0%80%3Fcode%3D[REDACTED]",
            ),
            (
                "question_mark_in_credential_value",
                "https://example.com/?token=fa?ke&x=1",
                "https://example.com/?token=[REDACTED]&x=1",
            ),
            (
                "encoded_nested_user_info",
                "https://proxy.example.com/?url=https%3A%2F%2Fuser%3Apw%40db.example.com%2Fx&y=1",
                "https://proxy.example.com/?url=https%3A%2F%2Fdb.example.com%2Fx&y=1",
            ),
            (
                "encoded_nested_credential",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2Fcb%3Fcode%3Dfake123",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2Fcb%3Fcode%3D[REDACTED]",
            ),
            (
                "encoded_nested_credential_with_punctuation",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2F%3Ftoken%3Dfake%29tail&page=2",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2F%3Ftoken%3D[REDACTED]&page=2",
            ),
            (
                "encoded_nested_fragment_credential",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2Fcb%23access_token%3Dfake%26state%3Dok&page=2",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2Fcb%23access_token%3D[REDACTED]%26state%3Dok&page=2",
            ),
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
            ("short_bearer_value", "https://example.com/?h=Bearer%20fixture", "https://example.com/?h=[REDACTED]"),
            (
                "encoded_nested_bearer_search_kept",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2Fsearch%3Fq%3Dbearer%2Bbond%2Bprices",
                "https://example.com/?next=https%3A%2F%2Fexample.org%2Fsearch%3Fq%3Dbearer%2Bbond%2Bprices",
            ),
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

    @parameterized.expand(
        [
            (
                "url_in_sentence",
                "Fetching 'https://user:pw@example.com/a?api_key=abc&page=2#x' failed",
                "Fetching 'https://example.com/a?api_key=[REDACTED]&page=2#x' failed",
            ),
            (
                "two_urls",
                "from http://example.com/?token=a to wss://u:p@example.com/s",
                "from http://example.com/?token=[REDACTED] to wss://example.com/s",
            ),
            ("secret_shape_outside_url", "key phx_fakeSecret123 rejected", "key [REDACTED] rejected"),
            ("posthog_key_after_bearer", "Authorization: Bearer phx_fakeSecret123", "Authorization: [REDACTED]"),
            ("posthog_key_inside_bearer", "sent Bearer abc.phx_fakeSecret123.rest0123 ok", "sent [REDACTED] ok"),
            ("bearer_token_with_underscore", "sent Bearer abc_def_ghi_jkl_0123 ok", "sent [REDACTED] ok"),
            (
                "lowercase_bearer_token_in_a_header",
                "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
                "Authorization: [REDACTED]",
            ),
            (
                "short_bearer_token_in_a_json_header",
                'headers {"authorization": "Bearer abcdefgh"} sent',
                'headers {"authorization": "[REDACTED]"} sent',
            ),
            (
                "credentials_in_fragment",
                "redirect to https://example.com/cb#access_token=fake&state=s&next=https://u:pw@example.com/x done",
                "redirect to https://example.com/cb#access_token=[REDACTED]&state=s&next=https://example.com/x done",
            ),
            (
                "routed_fragment",
                "open https://example.com/#/callback?access_token=demo now",
                "open https://example.com/#/callback?access_token=[REDACTED] now",
            ),
            (
                "punctuation_ends_a_credential_value_in_text",
                "login https://example.com/?password=hunter2)tail&a=pre'fix,part done",
                "login https://example.com/?password=[REDACTED])tail&a=pre'fix,part done",
            ),
            (
                "hash_router_query",
                "open https://example.com/#/reset?token=fake&step=2 now",
                "open https://example.com/#/reset?token=[REDACTED]&step=2 now",
            ),
            (
                "bearer_in_url_without_digit",
                "GET https://example.com/?h=Bearer%20onlyletterstoken done",
                "GET https://example.com/?h=[REDACTED] done",
            ),
            (
                "short_bearer_token_in_an_authorization_parameter",
                "GET https://example.com/?authorization=Bearer%20OnlyLetters&page=2 failed",
                "GET https://example.com/?authorization=[REDACTED]&page=2 failed",
            ),
            ("backslash_user_info", "GET https:\\\\user:pw@example.com/a failed", "GET https:\\\\example.com/a failed"),
            *[
                (
                    f"password_with_{name}",
                    f"connecting to postgres://app:p{char}ss@db.example.com/x now",
                    "connecting to postgres://db.example.com/x now",
                )
                for name, char in [("quote", "'")]
            ],
            (
                "apostrophe_in_password",
                "GET https://user:pa'ss@example.com/a failed",
                "GET https://example.com/a failed",
            ),
            (
                "apostrophe_in_a_user_name_with_a_password",
                "GET https://o'brien:fixture@example.com/x done",
                "GET https://example.com/x done",
            ),
            (
                "exclamation_mark_in_a_password",
                "GET https://example.com/?password=!hunter2 done",
                "GET https://example.com/?password=[REDACTED] done",
            ),
            (
                "question_mark_in_fragment_credential",
                "open https://example.com/cb#access_token=fa?ke&state=s now",
                "open https://example.com/cb#access_token=[REDACTED]&state=s now",
            ),
            (
                "urls_joined_by_comma",
                "allowed https://example.com/a,https://user:pw@example.org/b now",
                "allowed https://example.com/a,https://example.org/b now",
            ),
            (
                "at_sign_in_nested_password",
                "GET https://example.com/cb?next=https://user:first@second@example.org/a&page=2 failed",
                "GET https://example.com/cb?next=https://example.org/a&page=2 failed",
            ),
            (
                "apostrophe_in_path",
                "GET https://example.com/O'Brien?token=fake&page=2 failed",
                "GET https://example.com/O'Brien?token=[REDACTED]&page=2 failed",
            ),
            (
                "apostrophe_and_comma_in_path",
                "GET https://example.com/a',b?token=fake failed",
                "GET https://example.com/a',b?token=[REDACTED] failed",
            ),
            (
                "credential_then_comma_joined_url",
                "hosts https://a.example.com/?token=fake,https://u:pw@b.example.com/?event=signup done",
                "hosts https://a.example.com/?token=[REDACTED],https://b.example.com/?event=signup done",
            ),
            (
                "invalid_port_then_at_in_query",
                "GET https://example.com:bad/path?password=demo@placeholder failed",
                "GET https://example.com:bad/path?password=[REDACTED] failed",
            ),
            (
                "json_inside_a_json_string",
                '{"log":"{\\"url\\":\\"https://example.com/?token=fake\\",\\"status\\":500}"}',
                '{"log":"{\\"url\\":\\"https://example.com/?token=[REDACTED]\\",\\"status\\":500}"}',
            ),
            (
                "bracketed_url_then_colon_field",
                "Fetch (https://example.com/?token=fake):status=503",
                "Fetch (https://example.com/?token=[REDACTED]):status=503",
            ),
            (
                "bracketed_url_with_ipv6_host_and_port",
                "see [https://[::1]:8443/?token=fake] done",
                "see [https://[::1]:8443/?token=[REDACTED]] done",
            ),
            (
                "question_mark_in_search_text_kept",
                "GET https://example.com/search?q=what?code=404 done",
                "GET https://example.com/search?q=what?code=404 done",
            ),
            (
                "slash_and_question_mark_in_search_text_kept",
                "GET https://example.com/docs?q=why/path?code=404 done",
                "GET https://example.com/docs?q=why/path?code=404 done",
            ),
            (
                "credential_then_comma_fields",
                "GET https://example.com/?token=fixture,status=503,attempt=2",
                "GET https://example.com/?token=[REDACTED],status=503,attempt=2",
            ),
            (
                "credential_then_comma_credential",
                "GET https://example.com/?token=fixture,api_key=fixture done",
                "GET https://example.com/?token=[REDACTED],api_key=[REDACTED] done",
            ),
            (
                "bracketed_url_then_sentence_end",
                "See (https://example.com/?token=fixture).",
                "See (https://example.com/?token=[REDACTED]).",
            ),
            (
                "safe_value_then_comma_fields",
                "url=https://example.com/docs?event=signup,status=failed&code=503",
                "url=https://example.com/docs?event=signup,status=failed&code=503",
            ),
            (
                "empty_credential_value_kept",
                "GET https://example.com/?password=&page=2 done",
                "GET https://example.com/?password=&page=2 done",
            ),
            (
                "credential_name_after_punctuation",
                "GET https://example.com/?page=2&(token=fixture) done",
                "GET https://example.com/?page=2&(token=[REDACTED]) done",
            ),
            (
                "redirect_path_with_nested_query",
                "GET https://example.com/login?next=/cb?code=fake done",
                "GET https://example.com/login?next=/cb?code=[REDACTED] done",
            ),
            (
                "safe_value_then_comma_joined_url",
                "GET https://a.example.com/?page=1,https://b.example.com/?token=fake done",
                "GET https://a.example.com/?page=1,https://b.example.com/?token=[REDACTED] done",
            ),
            (
                "encoded_url_then_comma_field",
                "url=https://a.example.com/?next=https%3A%2F%2Fb.example.com%2F%3Fcode%3Dfake,status=503",
                "url=https://a.example.com/?next=https%3A%2F%2Fb.example.com%2F%3Fcode%3D[REDACTED],status=503",
            ),
            (
                "invalid_port_then_at_in_path_kept",
                "GET https://example.com:bad/docs/@alice/profile failed",
                "GET https://example.com:bad/docs/@alice/profile failed",
            ),
            (
                "invalid_port_then_at_in_a_file_name_kept",
                "GET https://example.com:bad/report@v2 failed",
                "GET https://example.com:bad/report@v2 failed",
            ),
            (
                "escaped_backslash_in_json_credential",
                '{"url":"https://example.com/?token=ab\\\\","status":500}',
                '{"url":"https://example.com/?token=[REDACTED]\\\\","status":500}',
            ),
            (
                "encoded_url_then_comma_joined_url",
                "next https://a.example.com/?next=https%3A%2F%2Fb.example.com%2F%3Fcode%3Dfake,https://c.example.com/about done",
                "next https://a.example.com/?next=https%3A%2F%2Fb.example.com%2F%3Fcode%3D[REDACTED],https://c.example.com/about done",
            ),
            (
                "json_field_with_an_email_after_a_url_kept",
                '{"url":"https://example.com","owner":"alice@example.org"}',
                '{"url":"https://example.com","owner":"alice@example.org"}',
            ),
            (
                "secret_field_name_after_a_url",
                "url=https://docs.example.org,phx_fixture=someone@example.net",
                "url=https://docs.example.org,[REDACTED]=someone@example.net",
            ),
            (
                "comma_fields_after_a_url_without_query_kept",
                "url=https://example.com,code=200,authorization=alice@example.org",
                "url=https://example.com,code=200,authorization=alice@example.org",
            ),
            (
                "bearer_search_of_joined_words_kept",
                "GET https://example.com/search?q=bearer+corporate-bond+fixed_rate done",
                "GET https://example.com/search?q=bearer+corporate-bond+fixed_rate done",
            ),
            (
                "bearer_word_in_url_kept",
                "GET https://example.com/search?q=bearer+bond done",
                "GET https://example.com/search?q=bearer+bond done",
            ),
            (
                "invalid_port_then_at_in_query_value",
                "GET https://example.com:bad?token=prefix@secretSuffix failed",
                "GET https://example.com:bad?token=[REDACTED] failed",
            ),
            (
                "fragment_credential_then_closing_paren",
                "Redirect (https://example.com/cb#access_token=fake),status=401",
                "Redirect (https://example.com/cb#access_token=[REDACTED]),status=401",
            ),
            (
                "query_credential_then_closing_paren",
                "Redirect (https://example.com/cb?token=fake) done",
                "Redirect (https://example.com/cb?token=[REDACTED]) done",
            ),
            (
                "closing_paren_before_ampersand",
                "GET (https://example.com/?token=a)&b=1) done",
                "GET (https://example.com/?token=[REDACTED])&b=1) done",
            ),
            (
                "bracketed_url_then_fields_kept",
                "(https://example.com/?token=fake),status=failed&code=503",
                "(https://example.com/?token=[REDACTED]),status=failed&code=503",
            ),
            (
                "bracketed_url_then_comma_joined_url",
                "(https://a.example.com/?token=fake),https://b.example.com/?token=fake done",
                "(https://a.example.com/?token=[REDACTED]),https://b.example.com/?token=[REDACTED] done",
            ),
            (
                "bracketed_url_with_apostrophe_in_path",
                "see (https://example.com/O'Brien?token=fake),status=failed",
                "see (https://example.com/O'Brien?token=[REDACTED]),status=failed",
            ),
            (
                "user_info_host_then_email_field",
                "url=https://u:p@api.example.com,owner=someone@example.org done",
                "url=https://api.example.com,owner=someone@example.org done",
            ),
            (
                "bracketed_url_with_parens_in_path",
                "see (https://example.com/wiki/Foo_(bar)?token=fake) done",
                "see (https://example.com/wiki/Foo_(bar)?token=[REDACTED]) done",
            ),
            (
                "bearer_with_encoded_punctuation_in_url",
                "GET https://example.com/?h=Bearer%20opaque%2Etoken done",
                "GET https://example.com/?h=[REDACTED] done",
            ),
            (
                "key_then_encoded_slash_keeps_path",
                "GET https://example.com/keys/phx_fake%2Fdetails done",
                "GET https://example.com/keys/[REDACTED]%2Fdetails done",
            ),
            (
                "quoted_credential_url_then_colon_field",
                "GET 'https://example.com/?token=fake':status=500",
                "GET 'https://example.com/?token=[REDACTED]':status=500",
            ),
            (
                "short_jwt_like_bearer_in_url",
                "GET https://example.com/?h=Bearer%20fake.jwt-token done",
                "GET https://example.com/?h=[REDACTED] done",
            ),
            (
                "key_then_encoded_space_keeps_next_word",
                "GET https://example.com/?q=phx_example%20public done",
                "GET https://example.com/?q=[REDACTED]%20public done",
            ),
            (
                "quoted_credential_url_then_fields",
                "url='https://example.com/?token=fake',status=failed",
                "url='https://example.com/?token=[REDACTED]',status=failed",
            ),
            (
                "password_starting_with_quote",
                "connecting to postgres://app:'ss@db.example.com/x now",
                "connecting to postgres://db.example.com/x now",
            ),
            (
                "tab_in_scheme_user_info",
                "GET ht\ttps://user:pw@example.com/a failed",
                "GET ht\ttps://example.com/a failed",
            ),
        ]
    )
    def test_scrubs_log_text(self, _name: str, text: str, expected: str) -> None:
        assert scrub_log_text(text) == expected
        assert scrub_log_text(expected) == expected

    @parameterized.expand(
        [
            (
                "completion_line",
                "Function completed in 12ms. Sync: 0ms. Mem: 0.17kb. Ops: 28. Event: 'https://us.posthog.com/project/1/events/0190a1b2-c3d4/2026-12-01T12:00:00.000Z'",
            ),
            (
                "flag_call_link",
                "Event: 'https://us.posthog.com/project/1/events/0190a1b2/2026-12-01T12:00:00Z?event=%24feature_flag_called'",
            ),
            (
                "json_body",
                'Fetch response:, {"status":200,"body":{"next":"https://api.example.com/v1/items?page=2&limit=50"}}',
            ),
            (
                "stack_trace",
                "Traceback (most recent call last):\n  File \"/app/posthog/api/utils.py\", line 12, in fn\nKeyError: 'url'",
            ),
            ("email_and_public_key", "Sending to someone@example.com with project token phc_fakePublicKey123"),
            ("credential_words_in_prose", "Missing token, key or secret. Check the password and the Bearer header."),
            ("bearer_without_token_shape", "Expected Bearer authentication-required, got Bearer <token>"),
            ("bearer_short_token", "Retry with Bearer v2 after 30s"),
            ("secret_like_substrings", "task-0123456789abcdef0123 risk-assessment-weekly ghost_user phase_2 xoxo"),
            (
                "urls_without_credentials",
                "postgres://localhost:5432/posthog and rediss://example.com:6379/0 and http://[::1]:8000/x",
            ),
            ("url_then_punctuation", "Read the docs (see https://posthog.com/docs/cdp)."),
            ("fragment_then_fields", "Read (https://example.com/help#setup),status=failed"),
            ("fragment_path_at", "https://example.com/#next=https://docs.example.com/users//alice@example.com"),
            ("fragment_login_hint", "https://example.com/cb#next=https://app.example.com&login_hint=user@example.org"),
            ("quoted_url_ending_in_a_safe_param", "Fetching 'https://example.com/?page=2' failed"),
            ("quoted_host_then_email", "https://host.example.com'by'someone@example.com"),
            (
                "invalid_port_before_a_comma_joined_url_kept",
                "hosts https://cdn.example.com:8443,https://assets.example.com/notice/@me done",
            ),
            (
                "invalid_port_then_at_in_fragment_kept",
                "GET https://example.com:bad/manual#contact=alice@example.com failed",
            ),
            ("quoted_query_then_fields_kept", "url='https://example.com/?event=signup',result=ok&code=200 done"),
            (
                "bearer_search_term_with_encoded_spaces_kept",
                "GET https://example.com/search?q=bearer%20bond%20prices done",
            ),
            (
                "bearer_search_term_with_encoded_spaces_and_year_kept",
                "GET https://example.com/search?q=bearer%20bond%20prices%20in%202024 done",
            ),
            ("bearer_search_term_with_a_year_kept", "GET https://example.com/search?q=bearer+bond+2026 done"),
            (
                "long_bearer_search_term_with_a_year_kept",
                "GET https://example.com/search?q=bearer+bond+market+prices+2026 done",
            ),
            (
                "bearer_search_term_with_an_encoded_comma_kept",
                "GET https://example.com/search?q=bearer+bond%2Cprices done",
            ),
            (
                "bearer_search_term_of_short_words_kept",
                "GET https://example.com/search?q=bearer+bond+market+prices done",
            ),
            ("quoted_url_without_query_then_fields_kept", "from='https://example.com/help',reason='upstream?code=503'"),
            ("host_only_url_then_email_field_kept", "url=https://docs.example.org,owner=someone@example.com done"),
            ("host_with_port_then_email_field_kept", "url=https://example.com:443,owner=someone@example.org done"),
            ("ipv6_host_then_email_field_kept", "url=https://[::1]:443,owner=someone@example.org done"),
            (
                "nested_url_then_email_field_kept",
                "GET https://example.com/cb?next=https://example.org,owner=someone@example.net done",
            ),
            ("quoted_urls_then_email_kept", "'https://a.example.com/x'ws://b.example.com'someone@example.com' done"),
            ("json_url_with_port_then_email", '{"url":"https://example.com:8000","email":"someone@example.com"}'),
            ("json_url_then_email", '{"url":"https://example.com","email":"someone@example.com"}'),
            ("file_url_in_fragment", "See https://example.com/ci#file:///build@cache/report.log for details"),
            ("non_url_schemes", "mailto:someone@example.com and file:///build@cache/report.log"),
            ("unicode_and_emoji", "🦔 café 日本語 https://example.com/日本?q=café"),
            ("empty", ""),
        ]
    )
    def test_log_text_keeps_lines_without_credentials(self, _name: str, text: str) -> None:
        assert scrub_log_text(text) == text

    @parameterized.expand([("none", None), ("int", 42), ("bytes", b"https://u:p@example.com")])
    def test_log_text_passes_a_non_string_through(self, _name: str, value: object) -> None:
        assert scrub_log_text(value) is value

    def test_log_event_scrubs_keys_and_values_of_nested_mappings(self) -> None:
        url = "https://user:pw@example.com/a?api_key=abc"
        scrubbed = "https://example.com/a?api_key=[REDACTED]"
        safe_target = urlsplit("https://example.com/a")
        client = _ClientWithUrlInStr(url)
        event = {
            "event": url,
            "request": OrderedDict({url: [url]}),
            "payload": {"body": {"filters": {"callback": url, "page": 2}}},
            "target": urlsplit(url),
            "safe_target": safe_target,
            "client": client,
            "error": ValueError(f"404 for url: {url}"),
            "count": 3,
        }

        scrubbed_event = scrub_log_event(None, "info", event)

        assert json.loads(json.dumps(scrubbed_event, default=str)) == {
            "event": scrubbed,
            "request": {scrubbed: [scrubbed]},
            "payload": {"body": {"filters": {"callback": scrubbed, "page": 2}}},
            "target": list(urlsplit(scrubbed)),
            "safe_target": list(safe_target),
            "client": f"client for {scrubbed}",
            "error": f"404 for url: {scrubbed}",
            "count": 3,
        }
        assert repr(scrubbed_event["error"]) == repr(ValueError(f"404 for url: {scrubbed}"))
        rendered = json.loads(structlog.processors.JSONRenderer()(None, "info", dict(scrubbed_event)))
        assert rendered["error"] == repr(ValueError(f"404 for url: {scrubbed}"))
        assert scrubbed_event["target"] == urlsplit(scrubbed)

    def test_log_event_keeps_a_nested_value_it_cannot_read(self) -> None:
        unreadable = _UnreadableMapping(url="https://user:pw@example.com/a")

        scrubbed_event = scrub_log_event(None, "info", {"extra": {"inner": unreadable}})

        assert scrubbed_event["extra"]["inner"] is unreadable

    def test_log_event_keeps_entries_whose_keys_match_after_scrubbing(self) -> None:
        first = "https://example.com/a?api_key=one"
        second = "https://example.com/a?api_key=two"
        third = "https://example.com/a?api_key=three"
        scrubbed = "https://example.com/a?api_key=[REDACTED]"

        assert scrub_log_event(
            None, "info", {first: 1, "nested": {first: 1, second: 2, f"{scrubbed} (2)": "kept", third: 3}}
        ) == {
            scrubbed: 1,
            "nested": {scrubbed: 1, f"{scrubbed} (3)": 2, f"{scrubbed} (2)": "kept", f"{scrubbed} (4)": 3},
        }

    def test_log_event_keeps_a_null_from_an_objects_own_serializer(self) -> None:
        scrubbed_event = scrub_log_event(
            None, "info", {"record": _RecordWithOwnSerializer("https://user:pw@example.com/a", None)}
        )
        rendered = json.loads(structlog.processors.JSONRenderer()(None, "info", dict(scrubbed_event)))

        assert rendered == {"record": None}

    @parameterized.expand(
        [
            (
                "serializer_with_credential",
                _RecordWithOwnSerializer("https://user:pw@example.com/a?api_key=abc"),
                {"url": "https://example.com/a?api_key=[REDACTED]", "page": 1},
            ),
            (
                "public_serializer",
                _RecordWithOwnSerializer("https://example.com/a?page=2"),
                {"url": "https://example.com/a?page=2", "page": 1},
            ),
            (
                "failing_serializer_with_credential",
                _RecordWithFailingSerializer("https://user:pw@example.com/a?api_key=abc"),
                "_RecordWithFailingSerializer(url='https://example.com/a?api_key=[REDACTED]')",
            ),
            (
                "lazy_query_with_credential",
                _LazyQuery("https://user:pw@example.com/a?api_key=abc"),
                "<_LazyQuery read 1 of https://example.com/a?api_key=[REDACTED]>",
            ),
            (
                "public_lazy_query",
                _LazyQuery("https://example.com/a?page=2"),
                "<_LazyQuery read 1 of https://example.com/a?page=2>",
            ),
        ]
    )
    def test_log_event_reads_an_object_once_when_the_sink_renders_it(
        self, _name: str, value: object, expected: object
    ) -> None:
        scrubbed_event = scrub_log_event(None, "info", {"record": value})
        rendered = json.loads(structlog.processors.JSONRenderer()(None, "info", dict(scrubbed_event)))

        assert rendered == {"record": expected}

    @parameterized.expand(
        [
            (
                "named_tuple",
                _Result(200, "https://example.com/a?page=2"),
                "_Result(status=200, url='https://example.com/a?page=2')",
            ),
            (
                "named_tuple_with_credential",
                _Result(200, "https://user:pw@example.com/a?api_key=abc"),
                "_Result(status=200, url='https://example.com/a?api_key=[REDACTED]')",
            ),
            ("ordered_dict", OrderedDict({"pages": [1, 2]}), "OrderedDict({'pages': [1, 2]})"),
            (
                "ordered_dict_with_an_object",
                OrderedDict({"on": date(2026, 12, 2)}),
                "OrderedDict({'on': datetime.date(2026, 12, 2)})",
            ),
            (
                "ordered_dict_with_credential",
                OrderedDict({"url": "https://user:pw@example.com/a"}),
                "OrderedDict({'url': 'https://example.com/a'})",
            ),
            (
                "multi_value_dict_with_credential",
                MultiValueDict({"next": ["https://user:pw@example.com/a"], "page": ["1", "2"]}),
                "<MultiValueDict: {'next': ['https://example.com/a'], 'page': ['1', '2']}>",
            ),
        ]
    )
    def test_log_event_keeps_container_types_on_the_console(self, _name: str, value: object, expected: str) -> None:
        scrubbed_event = scrub_log_event(None, "info", {"event": "done", "result": value})

        rendered = structlog.dev.ConsoleRenderer(colors=False)(None, "info", dict(scrubbed_event))

        assert rendered.endswith(f"result={expected}")

    @parameterized.expand(
        [
            ("multi_value_dict", MultiValueDict({"next": ["https://user:pw@example.com/a"], "page": ["1", "2"]})),
            ("query_dict", QueryDict("next=https://user:pw@example.com/a&page=1&page=2")),
        ]
    )
    def test_log_event_renders_a_scrubbed_multi_value_dict_as_json(self, _name: str, params: MultiValueDict) -> None:
        scrubbed_event = scrub_log_event(None, "info", {"params": params})

        rendered = json.loads(structlog.processors.JSONRenderer()(None, "info", dict(scrubbed_event)))
        assert rendered == {"params": {"next": "https://example.com/a", "page": "2"}}

    def test_log_event_renders_values_past_the_depth_cap_as_scrubbed_text(self) -> None:
        past_cap = {"callback": "https://user:pw@example.com/a", "pages": [1, 2]}
        nested: dict[str, object] = {"value": past_cap}
        for _ in range(5):
            nested = {"inner": nested}

        scrubbed_event = scrub_log_event(None, "info", {"extra": nested})

        rendered = json.loads(structlog.processors.JSONRenderer()(None, "info", dict(scrubbed_event)))
        for _ in range(6):
            rendered = rendered[next(iter(rendered))]
        assert rendered == {"value": "{'callback': 'https://example.com/a', 'pages': [1, 2]}"}

    def test_never_raises_on_deeply_nested_encoded_urls(self) -> None:
        url = "https://example.com/?code=fake"
        for _ in range(200):
            url = f"https://example.com/?next={quote(url, safe='')}"

        scrubbed = scrub_url_for_logs(url)

        assert scrubbed.endswith(REDACTED)
        assert "fake" not in scrubbed

    @parameterized.expand([("public", "page=2", False), ("credential", "code=fake", True)])
    def test_deeply_encoded_url_is_redacted_only_with_a_credential(
        self, _name: str, query: str, redacted: bool
    ) -> None:
        url = f"https://example.com/about?{query}"
        for _ in range(6):
            url = f"https://example.com/?next={quote(url, safe='')}"

        scrubbed = scrub_url_for_logs(url)

        assert (scrubbed == url, "fake" in scrubbed, scrubbed.endswith(REDACTED)) == (not redacted, False, redacted)

    def test_rendered_log_closes_a_color_on_a_changed_line(self) -> None:
        rendered = "\x1b[1mfirst\nhttps://user:pw@example.com/a\x1b[0m\nlast"

        assert scrub_rendered_log(None, "info", rendered) == "\x1b[1mfirst\nhttps://example.com/a\x1b[0m\nlast"

    @hypothesis_settings(max_examples=300, derandomize=True, deadline=None)
    @given(text=SAFE_TEXT)
    def test_log_text_keeps_random_text_without_credentials(self, text: str) -> None:
        assert scrub_log_text(text) == text

    @hypothesis_settings(max_examples=200, derandomize=True, deadline=None)
    @given(before=SAFE_TEXT, url=st.sampled_from(CREDENTIAL_URLS), after=SAFE_TEXT)
    def test_log_text_keeps_the_text_around_a_credential_url(self, before: str, url: str, after: str) -> None:
        assert scrub_log_text(f"{before} {url} {after}") == f"{before} {scrub_url_for_logs(url)} {after}"

    @hypothesis_settings(max_examples=500, derandomize=True, deadline=None)
    @given(text=st.text(alphabet=CHAOS_ALPHABET, max_size=80))
    def test_log_text_is_stable_on_random_noise(self, text: str) -> None:
        once = scrub_log_text(text)
        assert scrub_log_text(once) == once
        if not UNSAFE_NOISE.search(text):
            assert once == text
