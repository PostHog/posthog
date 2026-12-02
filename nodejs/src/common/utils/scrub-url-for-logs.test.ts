import { scrubLogText, scrubUrlForLogs } from '~/common/utils/scrub-url-for-logs'

const randomGenerator = (seed: number): (() => number) => {
    let state = seed >>> 0
    return () => {
        state = (state + 0x6d2b79f5) >>> 0
        let t = state
        t = Math.imul(t ^ (t >>> 15), t | 1)
        t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296
    }
}

const pick = <T>(random: () => number, items: readonly T[]): T => items[Math.floor(random() * items.length)]

const SAFE_WORDS = [
    'Function',
    'completed',
    'in',
    '12ms.',
    'Sync:',
    'Mem:',
    '0.17kb.',
    'Ops:',
    '28.',
    'Event:',
    'token',
    'tokens',
    'key',
    'secret',
    'password',
    'skip',
    'task-0123abcdef',
    'Bearer header',
    'Bearer authentication-required',
    'risk-assessment-weekly',
    'ghost_user',
    'phase_2',
    'phc_fakePublicKey123',
    'someone@example.com',
    '{"status":200,"ok":true}',
    '[1,2,3]',
    '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b',
    '2026-12-01T12:00:00.000Z',
    '/app/nodejs/src/cdp/utils.ts:12:5',
    'at',
    'TypeError:',
    '(reading',
    "'url')",
    'café',
    '日本語',
    '🦔',
    'a=1&b=2',
    '%20',
    'user:name',
    '\\n',
    '"quoted"',
] as const

const SAFE_URL_SCHEMES = ['http', 'https', 'ws', 'wss', 'postgres', 'redis'] as const
const SAFE_PARAM_NAMES = ['page', 'event', 'utm_source', 'q', 'limit', 'id', 'distinct_id', 'tokenize', 'keys'] as const

const randomAlnum = (random: () => number, length: number): string =>
    Array.from({ length }, () =>
        pick(random, [...'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'])
    ).join('')

const randomSafeUrl = (random: () => number): string => {
    const port = random() < 0.3 ? `:${Math.floor(random() * 65535)}` : ''
    const path = Array.from(
        { length: Math.floor(random() * 4) },
        () => `/${randomAlnum(random, 1 + Math.floor(random() * 8))}`
    ).join('')
    const params = Array.from(
        { length: Math.floor(random() * 4) },
        () => `${pick(random, SAFE_PARAM_NAMES)}=${randomAlnum(random, Math.floor(random() * 10))}`
    )
    const query = params.length ? `?${params.join('&')}` : ''
    return `${pick(random, SAFE_URL_SCHEMES)}://${randomAlnum(random, 3)}.example.com${port}${path}${query}`
}

const randomSafeText = (random: () => number): string =>
    Array.from({ length: 1 + Math.floor(random() * 12) }, () =>
        random() < 0.2 ? randomSafeUrl(random) : pick(random, SAFE_WORDS)
    ).join(pick(random, [' ', ' ', ', ', '\n', "'", ' | ']))

const CHAOS_ALPHABET = [...'abcdefxyzABCDEXYZ0123456789 :/?&=#@%._-+\'"[]{}()<>\n\t'] as const

const CREDENTIAL_URLS = [
    'https://user:hunter2@example.com/a',
    'https://example.com/cb?code=fake&state=s',
    'https://example.com/?personal_api_key=phx_fakeSecret123&event=signup',
    'rediss://:fake@example.com:6379/0',
] as const

const LONG_UNICODE_URL = `https://example.com/${'日本語-ünïcödé/'.repeat(200)}?q=caf%C3%A9&lang=日本`

describe('scrubUrlForLogs', () => {
    test.each([
        ['user_info', 'https://user:hunter2@example.com/a?b=1', 'https://example.com/a?b=1'],
        ['user_only', 'https://user@example.com/a', 'https://example.com/a'],
        ['scheme_relative_user_info', '//user:pw@example.com/x', '//example.com/x'],
        ['leading_whitespace_user_info', ' \nhttps://user:pw@example.com/x', ' \nhttps://example.com/x'],
        ['unparseable_with_at', 'http://user:p@ss@[::1/path', 'http://[::1/path'],
        ['at_in_path_kept', 'https://example.com/users/@me', 'https://example.com/users/@me'],
        ['triple_slash_user_info', 'https:///user:pw@example.com/a', 'https:///example.com/a'],
        ['backslash_user_info', 'https:\\\\user:pw@example.com\\a', 'https:\\\\example.com\\a'],
        ['backslash_at_in_path_kept', 'https://example.com\\@me', 'https://example.com\\@me'],
        ['slash_in_password', 'postgres://u:ab/cd@example.com/db', 'postgres://example.com/db'],
        ['question_mark_in_password', 'rediss://:pa?ss@example.com', 'rediss://example.com'],
        [
            'invalid_port_then_at_in_a_query_flag',
            'https://example.com:bad?contact@host&token=fake',
            'https://example.com:bad?contact@host&token=[REDACTED]',
        ],
        ['hash_in_password', 'rediss://:pa#ss@example.com/0', 'rediss://example.com/0'],
        ['empty_port_before_delimiter', 'rediss://:?fake@example.com/0', 'rediss://example.com/0'],
        ['file_path_at_kept', 'file:///build@cache/report.log', 'file:///build@cache/report.log'],
        ['tab_in_scheme_user_info', 'ht\ttps://user:pw@example.com/a', 'https://example.com/a'],
        ['mailto_kept', 'mailto:someone@example.com', 'mailto:someone@example.com'],
        ['fragment_dropped', 'https://example.com/a?b=1#access_token=abc', 'https://example.com/a?b=1'],
        ['token', 'https://example.com/?Token=abc', 'https://example.com/?Token=[REDACTED]'],
        ['api_key', 'https://example.com/?API_KEY=abc', 'https://example.com/?API_KEY=[REDACTED]'],
        [
            'nested_query_in_param',
            'https://example.com/cb?next=https://example.org/x?token=abc&page=2',
            'https://example.com/cb?next=https://example.org/x?token=[REDACTED]&page=2',
        ],
        ['question_mark_before_name', 'https://example.com/a?b?token=abc', 'https://example.com/a?b?token=[REDACTED]'],
        [
            'personal_api_key',
            'https://example.com/?personal_api_key=abc',
            'https://example.com/?personal_api_key=[REDACTED]',
        ],
        [
            'oauth_tokens',
            'https://example.com/cb?Access_Token=a&refresh_token=b&ID_TOKEN=c',
            'https://example.com/cb?Access_Token=[REDACTED]&refresh_token=[REDACTED]&ID_TOKEN=[REDACTED]',
        ],
        [
            'secrets_and_passwords',
            'https://example.com/?client_secret=a&Secret=b&password=c&PASSWD=d',
            'https://example.com/?client_secret=[REDACTED]&Secret=[REDACTED]&password=[REDACTED]&PASSWD=[REDACTED]',
        ],
        [
            'code_and_signature',
            'https://example.com/cb?Code=a&state=s&signature=b',
            'https://example.com/cb?Code=[REDACTED]&state=s&signature=[REDACTED]',
        ],
        [
            's3_presigned',
            'https://bucket.example.com/k?X-Amz-Credential=a%2Fb&X-Amz-Expires=60&X-Amz-Security-Token=t&X-Amz-Signature=s',
            'https://bucket.example.com/k?X-Amz-Credential=[REDACTED]&X-Amz-Expires=60&X-Amz-Security-Token=[REDACTED]&X-Amz-Signature=[REDACTED]',
        ],
        ['encoded_param_name', 'https://example.com/?api%5Fkey=abc', 'https://example.com/?api%5Fkey=[REDACTED]'],
        [
            'credential_name_suffixes',
            'https://example.com/?payment_intent_client_secret=a&csrf-token=b&x_api_key=c&x-api-key=d&event=$feature_flag_called',
            'https://example.com/?payment_intent_client_secret=[REDACTED]&csrf-token=[REDACTED]&x_api_key=[REDACTED]&x-api-key=[REDACTED]&event=$feature_flag_called',
        ],
        [
            'control_chars_in_param_name',
            'https://example.com/?to\tken=a&b=1',
            'https://example.com/?to\tken=[REDACTED]&b=1',
        ],
        [
            'unrelated_params_kept_in_order',
            'https://example.com/p?z=1&utm_source=x&a=%20b&flag&tokenize=y',
            'https://example.com/p?z=1&utm_source=x&a=%20b&flag&tokenize=y',
        ],
        [
            'public_key_kept',
            'https://example.com/?project=phc_fakePublicKey123',
            'https://example.com/?project=phc_fakePublicKey123',
        ],
        [
            'api_key_variants',
            'https://example.com/?Key=a&apikey=b&API-KEY=c&appid=d&auth=e&auth_token=f',
            'https://example.com/?Key=[REDACTED]&apikey=[REDACTED]&API-KEY=[REDACTED]&appid=[REDACTED]&auth=[REDACTED]&auth_token=[REDACTED]',
        ],
        [
            'oauth_exchange_params',
            'https://example.com/t?code_verifier=a&client_assertion=b&subject_token=c&actor_token=d&id_token_hint=e',
            'https://example.com/t?code_verifier=[REDACTED]&client_assertion=[REDACTED]&subject_token=[REDACTED]&actor_token=[REDACTED]&id_token_hint=[REDACTED]',
        ],
        [
            'azure_and_gcs_signed',
            'https://store.example.com/b?sv=1&sig=a&X-Goog-Credential=b&X-Goog-Signature=c',
            'https://store.example.com/b?sv=1&sig=[REDACTED]&X-Goog-Credential=[REDACTED]&X-Goog-Signature=[REDACTED]',
        ],
        ['secret_key_in_path', 'https://example.com/keys/phx_fakeSecret123/x', 'https://example.com/keys/[REDACTED]/x'],
        [
            'secret_key_shapes',
            'https://example.com/?a=phs_fake1&b=pha_fake2&c=phr_fake3&d=phh_fake4&e=phe_fake5',
            'https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]&e=[REDACTED]',
        ],
        ['bearer', 'https://example.com/?h=Bearer%20fake.jwt-token-1', 'https://example.com/?h=[REDACTED]'],
        ['bearer_with_space', 'Bearer fake.jwt-token-1 sent', '[REDACTED] sent'],
        ['bearer_lowercase', 'https://example.com/?h=bearer%20fake.jwt-token-1', 'https://example.com/?h=[REDACTED]'],
        [
            'bearer_encoded_token',
            'https://example.com/?h=Bearer%20fake%2Ejwt%2Dtoken&x=1',
            'https://example.com/?h=[REDACTED]&x=1',
        ],
        [
            'secret_after_encoded_delimiter',
            'https://example.com/?next=%2Fkeys%2Fphx_fakeSecret123',
            'https://example.com/?next=%2Fkeys%2F[REDACTED]',
        ],
        [
            'secret_with_encoded_separator',
            'https://example.com/keys/phx%5FfakeSecret123/x',
            'https://example.com/keys/[REDACTED]/x',
        ],
        ['encoded_token_body', 'https://example.com/?a=phx_fake%31secret&b=1', 'https://example.com/?a=[REDACTED]&b=1'],
        ['bearer_with_slash', 'Bearer fake/token+x=1 sent', '[REDACTED] sent'],
        [
            'anthropic_and_openai_keys',
            'https://example.com/?a=sk-ant-fake_key-1&b=sk-fakeFakeFakeFake1234',
            'https://example.com/?a=[REDACTED]&b=[REDACTED]',
        ],
        ['short_sk_kept', 'https://example.com/?a=sk-short', 'https://example.com/?a=sk-short'],
        [
            'github_tokens',
            'https://example.com/?a=ghp_fake1&b=gho_fake2&c=ghu_fake3&d=ghs_fake4&e=ghr_fake5&f=github_pat_fake_6',
            'https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]&d=[REDACTED]&e=[REDACTED]&f=[REDACTED]',
        ],
        [
            'slack_tokens',
            'https://example.com/?a=xoxb-fake-1&b=xoxp-fake-2&c=xoxa-fake-3',
            'https://example.com/?a=[REDACTED]&b=[REDACTED]&c=[REDACTED]',
        ],
        [
            'shapes_inside_words_kept',
            'https://example.com/graphs_total/task-0123456789abcdef0123',
            'https://example.com/graphs_total/task-0123456789abcdef0123',
        ],
        ['long_unicode_path', LONG_UNICODE_URL, LONG_UNICODE_URL],
        [
            'user_info_in_a_redirect_value',
            'https://example.com/cb?next=https://u:pw@example.org/x&page=2',
            'https://example.com/cb?next=https://example.org/x&page=2',
        ],
        ['short_bearer_value', 'https://example.com/?h=Bearer%20fixture', 'https://example.com/?h=[REDACTED]'],
        ['none', null, ''],
        ['non_str', 42, '42'],
        ['not_a_url', 'plain text', 'plain text'],
        ['undefined', undefined, ''],
    ])('%s', (_name, value, expected) => {
        expect(scrubUrlForLogs(value)).toBe(expected)
    })

    test('returns an empty string for a value that cannot print', () => {
        const unprintable = {
            toString(): string {
                throw new Error('no')
            },
        }
        expect(scrubUrlForLogs(unprintable)).toBe('')
    })

    test.each([
        [
            'url_in_sentence',
            "Fetching 'https://user:pw@example.com/a?api_key=abc&page=2#x' failed",
            "Fetching 'https://example.com/a?api_key=[REDACTED]&page=2#x' failed",
        ],
        [
            'two_urls',
            'from http://example.com/?token=a to wss://u:p@example.com/s',
            'from http://example.com/?token=[REDACTED] to wss://example.com/s',
        ],
        ['secret_shape_outside_url', 'key phx_fakeSecret123 rejected', 'key [REDACTED] rejected'],
        ['posthog_key_after_bearer', 'Authorization: Bearer phx_fakeSecret123', 'Authorization: [REDACTED]'],
        ['posthog_key_inside_bearer', 'sent Bearer abc.phx_fakeSecret123.rest0123 ok', 'sent [REDACTED] ok'],
        [
            'credentials_in_fragment',
            'redirect to https://example.com/cb#access_token=fake&state=s&next=https://u:pw@example.com/x done',
            'redirect to https://example.com/cb#access_token=[REDACTED]&state=s&next=https://example.com/x done',
        ],
        ['apostrophe_in_password', "GET https://user:pa'ss@example.com/a failed", 'GET https://example.com/a failed'],
        [
            'question_mark_in_fragment_credential',
            'open https://example.com/cb#access_token=fa?ke&state=s now',
            'open https://example.com/cb#access_token=[REDACTED]&state=s now',
        ],
        [
            'punctuation_ends_a_credential_value_in_text',
            "login https://example.com/?password=hunter2)tail&a=pre'fix,part done",
            "login https://example.com/?password=[REDACTED])tail&a=pre'fix,part done",
        ],
        [
            'hash_router_query',
            'open https://example.com/#/reset?token=fake&step=2 now',
            'open https://example.com/#/reset?token=[REDACTED]&step=2 now',
        ],
        [
            'bearer_search_term_kept',
            'GET https://example.com/search?q=bearer+bond done',
            'GET https://example.com/search?q=bearer+bond done',
        ],
        [
            'bearer_search_term_with_encoded_spaces_kept',
            'GET https://example.com/search?q=bearer%20bond%20prices done',
            'GET https://example.com/search?q=bearer%20bond%20prices done',
        ],
        [
            'bearer_with_encoded_punctuation_in_url',
            'GET https://example.com/?h=Bearer%20opaque%2Etoken done',
            'GET https://example.com/?h=[REDACTED] done',
        ],
        [
            'bearer_search_term_of_short_words_kept',
            'GET https://example.com/search?q=bearer+bond+market+prices done',
            'GET https://example.com/search?q=bearer+bond+market+prices done',
        ],
        [
            'short_jwt_like_bearer_in_url',
            'GET https://example.com/?h=Bearer%20fake.jwt-token done',
            'GET https://example.com/?h=[REDACTED] done',
        ],
        [
            'host_only_url_then_email_field_kept',
            'url=https://docs.example.org,owner=someone@example.com done',
            'url=https://docs.example.org,owner=someone@example.com done',
        ],
        [
            'host_with_port_then_email_field_kept',
            'url=https://example.com:443,owner=someone@example.org done',
            'url=https://example.com:443,owner=someone@example.org done',
        ],
        [
            'ipv6_host_then_email_field_kept',
            'url=https://[::1]:443,owner=someone@example.org done',
            'url=https://[::1]:443,owner=someone@example.org done',
        ],
        [
            'nested_url_then_email_field_kept',
            'GET https://example.com/cb?next=https://example.org,owner=someone@example.net done',
            'GET https://example.com/cb?next=https://example.org,owner=someone@example.net done',
        ],
        [
            'bracketed_url_then_comma_joined_url',
            '(https://a.example.com/?token=fake),https://b.example.com/?token=fake done',
            '(https://a.example.com/?token=[REDACTED]),https://b.example.com/?token=[REDACTED] done',
        ],
        [
            'bracketed_url_with_parens_in_path',
            'see (https://example.com/wiki/Foo_(bar)?token=fake) done',
            'see (https://example.com/wiki/Foo_(bar)?token=[REDACTED]) done',
        ],
        [
            'apostrophe_in_bracketed_url_then_fields_kept',
            "see (https://example.com/O'Brien?token=fake),status=failed",
            "see (https://example.com/O'Brien?token=[REDACTED]),status=failed",
        ],
        [
            'user_info_host_then_email_field_kept',
            'url=https://u:p@api.example.com,owner=someone@example.org done',
            'url=https://api.example.com,owner=someone@example.org done',
        ],
        [
            'bearer_search_of_many_words_kept',
            'GET https://example.com/search?q=bearer+bond+market+prices+2026 done',
            'GET https://example.com/search?q=bearer+bond+market+prices+2026 done',
        ],
        [
            'bracketed_url_then_colon_field',
            'Fetch (https://example.com/?token=fake):status=503',
            'Fetch (https://example.com/?token=[REDACTED]):status=503',
        ],
        [
            'bracketed_url_with_ipv6_host_and_port',
            'see [https://[::1]:8443/?token=fake] done',
            'see [https://[::1]:8443/?token=[REDACTED]] done',
        ],
        [
            'question_mark_in_search_text_kept',
            'GET https://example.com/search?q=what?code=404 done',
            'GET https://example.com/search?q=what?code=404 done',
        ],
        [
            'slash_and_question_mark_in_search_text_kept',
            'GET https://example.com/docs?q=why/path?code=404 done',
            'GET https://example.com/docs?q=why/path?code=404 done',
        ],
        [
            'credential_then_comma_fields',
            'GET https://example.com/?token=fixture,status=503,attempt=2',
            'GET https://example.com/?token=[REDACTED],status=503,attempt=2',
        ],
        [
            'invalid_port_then_at_in_path_kept',
            'GET https://example.com:bad/docs/@alice/profile failed',
            'GET https://example.com:bad/docs/@alice/profile failed',
        ],
        [
            'bracketed_url_then_sentence_end',
            'See (https://example.com/?token=fixture).',
            'See (https://example.com/?token=[REDACTED]).',
        ],
        [
            'safe_value_then_comma_fields',
            'url=https://example.com/docs?event=signup,status=failed&code=503',
            'url=https://example.com/docs?event=signup,status=failed&code=503',
        ],
        [
            'invalid_port_then_at_in_a_file_name_kept',
            'GET https://example.com:bad/report@v2 failed',
            'GET https://example.com:bad/report@v2 failed',
        ],
        [
            'credentials_joined_by_a_comma',
            'GET https://example.com/?token=fake,api_key=fake done',
            'GET https://example.com/?token=[REDACTED],api_key=[REDACTED] done',
        ],
        [
            'bearer_search_term_with_a_year_kept',
            'GET https://example.com/search?q=bearer+bond+2026 done',
            'GET https://example.com/search?q=bearer+bond+2026 done',
        ],
        [
            'key_then_encoded_slash_keeps_path',
            'GET https://example.com/keys/phx_fake%2Fdetails done',
            'GET https://example.com/keys/[REDACTED]%2Fdetails done',
        ],
        [
            'bracketed_url_then_fields_kept',
            '(https://example.com/?token=fake),status=failed&code=503',
            '(https://example.com/?token=[REDACTED]),status=failed&code=503',
        ],
        [
            'quoted_credential_url_then_colon_field',
            "GET 'https://example.com/?token=fake':status=500",
            "GET 'https://example.com/?token=[REDACTED]':status=500",
        ],
        [
            'key_then_encoded_space_keeps_next_word',
            'GET https://example.com/?q=phx_example%20public done',
            'GET https://example.com/?q=[REDACTED]%20public done',
        ],
        [
            'bearer_token_with_plus_in_url',
            'GET https://example.com/?authorization=Bearer%20fixture.A+BcDe0123&x=1 done',
            'GET https://example.com/?authorization=[REDACTED]&x=1 done',
        ],
        [
            'bearer_with_encoded_plus_in_url',
            'GET https://example.com/?h=Bearer%20abc%2Bdef done',
            'GET https://example.com/?h=[REDACTED] done',
        ],
        [
            'plus_joined_name_ending_in_a_credential_word_kept',
            'GET https://example.com/?page+code=500&x=1 done',
            'GET https://example.com/?page+code=500&x=1 done',
        ],
        [
            'bearer_token_after_a_short_word_and_plus_in_url',
            'GET https://example.com/?h=Bearer%20ab+cd3.ef4 done',
            'GET https://example.com/?h=[REDACTED] done',
        ],
        [
            'colon_in_a_parameter_name_kept',
            'GET https://example.com/?filter:code=200&x=1 done',
            'GET https://example.com/?filter:code=200&x=1 done',
        ],
        [
            'bearer_search_of_a_year_kept',
            'GET https://example.com/search?q=bearer+2026 done',
            'GET https://example.com/search?q=bearer+2026 done',
        ],
        [
            'bearer_search_of_joined_words_kept',
            'GET https://example.com/search?q=bearer+corporate-bond+fixed_rate done',
            'GET https://example.com/search?q=bearer+corporate-bond+fixed_rate done',
        ],
        [
            'unicode_parameter_name_ending_in_a_credential_word_kept',
            'GET https://example.com/reports?エラーcode=404&x=1 done',
            'GET https://example.com/reports?エラーcode=404&x=1 done',
        ],
        [
            'percent_encoded_key_prefix_in_path',
            'GET https://example.com/keys/%70hx_fakeSecret123/x done',
            'GET https://example.com/keys/[REDACTED]/x done',
        ],
        [
            'tab_inside_a_credential_name',
            'GET https://example.com/?to\tken=fixture-secret&x=1 done',
            'GET https://example.com/?to\tken=[REDACTED]&x=1 done',
        ],
        [
            'quote_inside_a_password',
            'GET https://user:pa"ss@example.com/path done',
            'GET https://example.com/path done',
        ],
        [
            'json_field_with_an_email_after_a_url_kept',
            '{"url":"https://example.com","owner":"alice@example.org"}',
            '{"url":"https://example.com","owner":"alice@example.org"}',
        ],
        [
            'letters_only_bearer_token_in_a_header',
            'Authorization: Bearer aBcDeFgHiJkLmNoPqRsTuVwXyZ',
            'Authorization: [REDACTED]',
        ],
        [
            'lowercase_bearer_token_in_a_header',
            'Authorization: Bearer abcdefghijklmnopqrstuvwxyz',
            'Authorization: [REDACTED]',
        ],
        [
            'short_bearer_token_in_an_authorization_parameter',
            'GET https://example.com/?authorization=Bearer%20OnlyLetters&page=2 failed',
            'GET https://example.com/?authorization=[REDACTED]&page=2 failed',
        ],
        [
            'short_bearer_token_in_a_json_header',
            'headers {"authorization": "Bearer abcdefgh"} sent',
            'headers {"authorization": "[REDACTED]"} sent',
        ],
        [
            'exclamation_mark_in_a_password',
            'GET https://example.com/?password=!hunter2 done',
            'GET https://example.com/?password=[REDACTED] done',
        ],
        [
            'apostrophe_in_a_user_name_with_a_password',
            "GET https://o'brien:fixture@example.com/x done",
            'GET https://example.com/x done',
        ],
        [
            'bearer_in_url_without_digit',
            'GET https://example.com/?h=Bearer%20onlyletterstoken done',
            'GET https://example.com/?h=[REDACTED] done',
        ],
        ['backslash_user_info', 'GET https:\\\\user:pw@example.com/a failed', 'GET https:\\\\example.com/a failed'],
        ['tab_in_scheme_user_info', 'GET ht\ttps://user:pw@example.com/a failed', 'GET ht\ttps://example.com/a failed'],
        [
            'urls_joined_by_comma',
            'hosts https://a.example.com/x,https://u:pw@b.example.com/y',
            'hosts https://a.example.com/x,https://b.example.com/y',
        ],
        [
            'user_info_in_query_value',
            'GET https://example.com/cb?next=https://u:pw@example.org/x&page=2 failed',
            'GET https://example.com/cb?next=https://example.org/x&page=2 failed',
        ],
        [
            'query_of_a_comma_joined_url',
            'hosts https://a.example.com/?page=1,https://b.example.com/?token=fake done',
            'hosts https://a.example.com/?page=1,https://b.example.com/?token=[REDACTED] done',
        ],
        [
            'credential_before_a_comma_joined_url',
            'hosts https://a.example.com/?token=fake,https://u:pw@b.example.com/?event=signup done',
            'hosts https://a.example.com/?token=[REDACTED],https://b.example.com/?event=signup done',
        ],
        [
            'fragment_credential_then_closing_paren',
            'Redirect (https://example.com/cb#access_token=fake),status=401',
            'Redirect (https://example.com/cb#access_token=[REDACTED]),status=401',
        ],
        [
            'invalid_port_before_a_comma_joined_url_kept',
            'hosts https://cdn.example.com:8443,https://assets.example.com/notice/@me done',
            'hosts https://cdn.example.com:8443,https://assets.example.com/notice/@me done',
        ],
        [
            'invalid_port_then_at_in_fragment_kept',
            'GET https://example.com:bad/manual#contact=alice@example.com failed',
            'GET https://example.com:bad/manual#contact=alice@example.com failed',
        ],
        [
            'json_inside_a_json_string',
            '{"log":"{\\"url\\":\\"https://example.com/?token=fake\\",\\"status\\":500}"}',
            '{"log":"{\\"url\\":\\"https://example.com/?token=[REDACTED]\\",\\"status\\":500}"}',
        ],
        [
            'json_escaped_backslash_before_closing_quote',
            '{"url":"https://example.com/?token=ab\\\\","status":500}',
            '{"url":"https://example.com/?token=[REDACTED]\\\\","status":500}',
        ],
        [
            'invalid_port_then_at_in_a_query_value',
            'GET https://example.com:bad?token=prefix@secretSuffix failed',
            'GET https://example.com:bad?token=[REDACTED] failed',
        ],
        [
            'quoted_safe_query_then_fields_kept',
            "url='https://example.com/?event=signup',result=ok&code=200 done",
            "url='https://example.com/?event=signup',result=ok&code=200 done",
        ],
        [
            'unencoded_redirect_query',
            'GET https://example.com/cb?next=https://example.org/x?token=fake&page=2 failed',
            'GET https://example.com/cb?next=https://example.org/x?token=[REDACTED]&page=2 failed',
        ],
        [
            'email_after_nested_url_kept',
            'GET https://example.com/?next=https://example.org&email=alice@example.com failed',
            'GET https://example.com/?next=https://example.org&email=alice@example.com failed',
        ],
        [
            'apostrophe_in_path',
            "GET https://example.com/O'Brien?token=fake&page=2 failed",
            "GET https://example.com/O'Brien?token=[REDACTED]&page=2 failed",
        ],
        [
            'apostrophe_path_in_json',
            '{"url":"https://example.com/O\'Brien?token=fake","status":500}',
            '{"url":"https://example.com/O\'Brien?token=[REDACTED]","status":500}',
        ],
        [
            'quoted_url_then_fields_kept',
            "Event: 'https://example.com/p?event=signup',status=500 done",
            "Event: 'https://example.com/p?event=signup',status=500 done",
        ],
        [
            'at_sign_in_nested_password',
            'GET https://example.com/cb?next=https://user:first@second@example.org/a&page=2 failed',
            'GET https://example.com/cb?next=https://example.org/a&page=2 failed',
        ],
        [
            'quoted_urls_then_email_kept',
            "'https://a.example.com/x'ws://b.example.com'someone@example.com' done",
            "'https://a.example.com/x'ws://b.example.com'someone@example.com' done",
        ],
        [
            'quoted_credential_url_then_fields',
            "url='https://example.com/?token=fake',status=failed",
            "url='https://example.com/?token=[REDACTED]',status=failed",
        ],
        [
            'quoted_url_without_query_then_fields_kept',
            "from='https://example.com/help',reason='upstream?code=503'",
            "from='https://example.com/help',reason='upstream?code=503'",
        ],
        [
            'quoted_credential_urls_joined_by_comma',
            "'https://a.example.com/?token=fake','https://b.example.com/?password=fake' failed",
            "'https://a.example.com/?token=[REDACTED]','https://b.example.com/?password=[REDACTED]' failed",
        ],
        [
            'apostrophe_and_comma_in_path',
            "GET https://example.com/a',b?token=fake failed",
            "GET https://example.com/a',b?token=[REDACTED] failed",
        ],
        [
            'quoted_url_with_safe_last_param',
            "Event: 'https://example.com/p?token=fake&event=signup' done",
            "Event: 'https://example.com/p?token=[REDACTED]&event=signup' done",
        ],
    ])('scrubLogText %s', (_name, text, expected) => {
        expect(scrubLogText(text)).toBe(expected)
        expect(scrubLogText(expected)).toBe(expected)
    })

    test.each([
        [
            'completion_line',
            "Function completed in 12ms. Sync: 0ms. Mem: 0.17kb. Ops: 28. Event: 'https://us.posthog.com/project/1/events/0190a1b2-c3d4/2026-12-01T12:00:00.000Z'",
        ],
        [
            'flag_call_link',
            "Event: 'https://us.posthog.com/project/1/events/0190a1b2/2026-12-01T12:00:00Z?event=%24feature_flag_called'",
        ],
        [
            'json_body',
            'Fetch response:, {"status":200,"body":{"next":"https://api.example.com/v1/items?page=2&limit=50"}}',
        ],
        [
            'stack_trace',
            "TypeError: Cannot read properties of undefined (reading 'url')\n    at fn (/app/nodejs/src/cdp/utils.ts:12:5)",
        ],
        ['email_and_public_key', 'Sending to someone@example.com with project token phc_fakePublicKey123'],
        ['credential_words_in_prose', 'Missing token, key or secret. Check the password and the Bearer header.'],
        ['bearer_without_token_shape', 'Expected Bearer authentication-required, got Bearer <token>'],
        ['secret_like_substrings', 'task-0123456789abcdef0123 risk-assessment-weekly ghost_user phase_2 xoxo'],
        [
            'urls_without_credentials',
            'postgres://localhost:5432/posthog and rediss://example.com:6379/0 and http://[::1]:8000/x',
        ],
        ['url_then_punctuation', 'Read the docs (see https://posthog.com/docs/cdp).'],
        ['fragment_then_fields', 'Read (https://example.com/help#setup),status=failed'],
        ['file_url_in_fragment', 'See https://example.com/ci#file:///build@cache/report.log for details'],
        ['non_url_schemes', 'mailto:someone@example.com and file:///build@cache/report.log'],
        ['unicode_and_emoji', '🦔 café 日本語 https://example.com/日本?q=café'],
        ['empty', ''],
    ])('scrubLogText keeps %s byte for byte', (_name, text) => {
        expect(scrubLogText(text)).toBe(text)
    })

    test('scrubLogText scrubs a url of ten million characters', () => {
        const text = `https://example.com/${'a'.repeat(10_000_000)}?token=fixture`
        expect(scrubLogText(text)).toBe(`https://example.com/${'a'.repeat(10_000_000)}?token=[REDACTED]`)
    })

    test.each([undefined, null, 42])('scrubLogText passes a non-string message %s through', (message) => {
        expect(scrubLogText(message as unknown as string)).toBe(message)
    })

    test('scrubLogText keeps random text without credentials byte for byte', () => {
        const random = randomGenerator(1)
        for (let i = 0; i < 2000; i++) {
            const text = randomSafeText(random)
            expect(scrubLogText(text)).toBe(text)
        }
    })

    test('scrubLogText keeps the text around a credential url byte for byte', () => {
        const random = randomGenerator(2)
        for (let i = 0; i < 500; i++) {
            const before = randomSafeText(random)
            const after = randomSafeText(random)
            const url = pick(random, CREDENTIAL_URLS)
            expect(scrubLogText(`${before} ${url} ${after}`)).toBe(`${before} ${scrubUrlForLogs(url)} ${after}`)
        }
    })

    test('scrubLogText is stable on random noise', () => {
        const random = randomGenerator(3)
        for (let i = 0; i < 2000; i++) {
            const text = Array.from({ length: Math.floor(random() * 80) }, () => pick(random, CHAOS_ALPHABET)).join('')
            const once = scrubLogText(text)
            expect(scrubLogText(once)).toBe(once)
            if (!/:[/\\]{2}|ph[sxarhe]_|gh[pousr]_|github_pat_|sk-|xox[bpa]-|bearer[\s+%]/i.test(text)) {
                expect(once).toBe(text)
            }
        }
    })
})
