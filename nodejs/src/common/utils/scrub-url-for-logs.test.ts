import { readFileSync } from 'fs'
import path from 'path'

import { parseJSON } from '~/common/utils/json-parse'
import { scrubLogFields, scrubLogText } from '~/common/utils/scrub-url-for-logs'

type Cases = {
    text: [string, string][]
    fields: [Record<string, unknown>, Record<string, unknown>][]
}
const readCases = (file: string): Cases =>
    parseJSON(readFileSync(path.join(__dirname, '../../../../common/log-scrubbing', file), 'utf8')) as Cases
const cases = readCases('cases.json')

describe('log scrubbing', () => {
    test.each(cases.text)('scrubLogText %j', (input, expected) => {
        expect(scrubLogText(input)).toBe(expected)
        expect(scrubLogText(expected)).toBe(expected)
    })

    test.each(cases.fields)('scrubLogFields %j', (input, expected) => {
        expect(scrubLogFields(input)).toStrictEqual(expected)
    })

    test.each([
        ['letters without a scheme', 'abcdefghij'.repeat(10_000)],
        ['hyphen-joined words', 'a-'.repeat(50_000)],
        ['a credential name then spaces without a separator', `token${' '.repeat(50_000)}x`],
        ['a megabyte of dotted words, each a possible name start', 'a.'.repeat(500_000)],
        ['names joined by colons, each followed by the rest of the text as its value', 'a:'.repeat(50_000)],
        ['credential fields after quoted cookies', `a="x"'Cookie:y;`.repeat(5_000), `a="x"'Cookie:[REDACTED]`],
        [
            'repeated cookie URL parameters',
            '/x?' + 'cookie=a&'.repeat(8_000),
            '/x?' + 'cookie=[REDACTED]&'.repeat(8_000),
        ],
    ])('scrubLogText stays linear on %s', (_name, text, expected = text) => {
        const started = performance.now()
        const scrubbed = scrubLogText(text)
        const elapsed = performance.now() - started
        expect(scrubbed).toBe(expected)
        expect(elapsed).toBeLessThan(100)
    })
})
