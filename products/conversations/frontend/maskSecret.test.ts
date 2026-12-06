import { maskSecret } from './maskSecret'

describe('maskSecret', () => {
    it.each([
        ['keeps only the last 4 characters', 'sk_live_0123456789abcd', '••••••••abcd'],
        ['masks a secret too short to keep a suffix', 'abcdefgh', '••••••••'],
        ['masks an empty secret', '', '••••••••'],
    ])('%s', (_description, secret, expected) => {
        expect(maskSecret(secret)).toBe(expected)
    })
})
