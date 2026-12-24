import { formatJSON } from './JSONEditorInput.utils'

describe('formatJSON', () => {
    it('pretty-prints JSON objects and arrays', () => {
        expect(formatJSON('{"channel_id":123,"tags":["a"]}')).toBe(
            '{\n  "channel_id": 123,\n  "tags": [\n    "a"\n  ]\n}'
        )
    })

    it('leaves input with an integer above Number.MAX_SAFE_INTEGER untouched instead of rounding it', () => {
        const payload = '{"channel_id": 1234567890123456789}'
        expect(formatJSON(payload)).toBe(payload)
    })

    it('leaves input with a lossy decimal untouched instead of rounding it', () => {
        const payload = '{"ratio": 1.1234567890123456789}'
        expect(formatJSON(payload)).toBe(payload)
    })

    it('still pretty-prints when a large number only appears inside a string', () => {
        expect(formatJSON('{"channel_id":"1234567890123456789"}')).toBe(
            '{\n  "channel_id": "1234567890123456789"\n}'
        )
    })

    it('still pretty-prints numbers that round-trip exactly through a double', () => {
        expect(formatJSON('{"count":9007199254740991,"ratio":0.1,"total":1e2}')).toBe(
            '{\n  "count": 9007199254740991,\n  "ratio": 0.1,\n  "total": 100\n}'
        )
    })

    it('passes bare values and invalid JSON through untouched', () => {
        expect(formatJSON('1234567890123456789')).toBe('1234567890123456789')
        expect(formatJSON('{"channel_id":')).toBe('{"channel_id":')
        expect(formatJSON('')).toBe('')
    })
})
