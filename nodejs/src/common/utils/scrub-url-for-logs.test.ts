import { scrubUrlForLogs } from '~/common/utils/scrub-url-for-logs'

describe('scrubUrlForLogs', () => {
    const longUnicodePath = `https://example.com/${'страница-'.repeat(40)}%E2%9C%93/end`

    test.each([
        ['user info', 'https://user:pw@example.com/a', 'https://example.com/a'],
        ['scheme-relative user info', '//user:pw@example.com/a', '//example.com/a'],
        ['unparseable authority', 'not a url user:p@ss@example.com/x', 'example.com/x'],
        ['fragment', 'https://example.com/a?b=1#access_token=abc', 'https://example.com/a?b=1'],
        [
            'credential params in any case',
            'https://example.com/?Token=a&API_KEY=b&personal_api_key=c&access_token=d&Refresh_Token=e&id_token=f&client_secret=g&secret=h&PASSWORD=i&passwd=j&code=k&signature=l&X-Amz-Signature=m&X-Amz-Credential=n&x-amz-security-token=o',
            'https://example.com/?Token=[REDACTED]&API_KEY=[REDACTED]&personal_api_key=[REDACTED]&access_token=[REDACTED]&Refresh_Token=[REDACTED]&id_token=[REDACTED]&client_secret=[REDACTED]&secret=[REDACTED]&PASSWORD=[REDACTED]&passwd=[REDACTED]&code=[REDACTED]&signature=[REDACTED]&X-Amz-Signature=[REDACTED]&X-Amz-Credential=[REDACTED]&x-amz-security-token=[REDACTED]',
        ],
        [
            'other params kept in order',
            'https://example.com/p?z=1&token=t&a=%20b&flag',
            'https://example.com/p?z=1&token=[REDACTED]&a=%20b&flag',
        ],
        [
            'public project key kept',
            'https://example.com/e?k=phc_fakePublic123',
            'https://example.com/e?k=phc_fakePublic123',
        ],
        ['secret key in the path', '/api/array/phx_fakeSecret123/config', '/api/array/[REDACTED]/config'],
        ['secret key in another param', '/e?api=phs_fake123&next=/x', '/e?api=[REDACTED]&next=/x'],
        ['bearer token', '/e?auth=Bearer%20fake.tok-en', '/e?auth=[REDACTED]'],
        ['github token', '/e?x=ghp_fakeToken123', '/e?x=[REDACTED]'],
        ['anthropic key', '/e?x=sk-ant-fake_key-1', '/e?x=[REDACTED]'],
        ['openai key', '/e?x=sk-fakefakefakefake12', '/e?x=[REDACTED]'],
        ['slack token', '/e?x=xoxb-123-fake', '/e?x=[REDACTED]'],
        ['long unicode path unchanged', longUnicodePath, longUnicodePath],
        ['undefined', undefined, ''],
        ['null', null, ''],
        ['non-string', 42, '42'],
    ])('%s', (_name, input, expected) => {
        expect(scrubUrlForLogs(input)).toBe(expected)
    })
})
