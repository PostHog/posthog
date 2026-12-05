import { serviceAccountLogo } from './serviceAccountLogo'

describe('serviceAccountLogo', () => {
    test.each([
        ['Claude agents', '/static/services/anthropic.svg'],
        ['Nightly Codex review', '/static/services/openai.svg'],
        ['GPT-5 triage', '/static/services/openai.svg'],
        ['Cursor background agent', '/static/services/cursor.svg'],
        ['Precursor sync', null],
        ['Data sync', null],
    ])('picks the logo for %s', (name, expected) => {
        expect(serviceAccountLogo(name)?.src ?? null).toBe(expected)
    })
})
