import { defaultConfig } from '~/common/config/config'

import {
    EmailTrackingCodeSigner,
    MESSAGE_CREATED_HEADER_NAME,
    hasEmailSigningKey,
    trackingCodeMintCounter,
} from './tracking-code'

const TRACKING_URL = 'http://localhost:8010'

const encodeRaw = (payload: string): string =>
    Buffer.from(payload, 'utf8').toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')

describe('email tracking code', () => {
    const signer = new EmailTrackingCodeSigner(defaultConfig.ENCRYPTION_SALT_KEYS, TRACKING_URL)

    describe('parse', () => {
        it.each([
            {
                name: 'roundtrips all invocation fields including distinctId (signed)',
                encoded: signer.generate({
                    functionId: 'fn-1',
                    id: 'inv-2',
                    teamId: 3,
                    parentRunId: 'batch-4',
                    state: { actionId: 'act-5' },
                    distinctId: 'user@example.com',
                }),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: 'batch-4',
                    isTest: false,
                    distinctId: 'user@example.com',
                    format: 'signed',
                },
            },
            {
                name: 'roundtrips the isTest flag for test sends',
                encoded: signer.generate(
                    {
                        functionId: 'fn-1',
                        id: 'inv-2',
                        teamId: 3,
                        parentRunId: 'batch-4',
                        state: { actionId: 'act-5' },
                        distinctId: 'user@example.com',
                    },
                    true
                ),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: 'batch-4',
                    isTest: true,
                    distinctId: 'user@example.com',
                    format: 'signed',
                },
            },
            {
                name: 'roundtrips isTest when neither actionId nor parentRunId is supplied',
                encoded: signer.generate({ functionId: 'fn-1', id: 'inv-2', teamId: 3 }, true),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: undefined,
                    parentRunId: undefined,
                    isTest: true,
                    distinctId: undefined,
                    format: 'signed',
                },
            },
            {
                name: 'roundtrips with UUID distinctId (signed)',
                encoded: signer.generate({
                    functionId: 'abc-123',
                    id: 'xyz-456',
                    teamId: 7,
                    distinctId: '550e8400-e29b-41d4-a716-446655440000',
                }),
                expected: {
                    functionId: 'abc-123',
                    invocationId: 'xyz-456',
                    teamId: '7',
                    actionId: undefined,
                    parentRunId: undefined,
                    isTest: false,
                    distinctId: '550e8400-e29b-41d4-a716-446655440000',
                    format: 'signed',
                },
            },
            {
                name: 'omits parentRunId and distinctId when not supplied (signed)',
                encoded: signer.generate({
                    functionId: 'fn-1',
                    id: 'inv-2',
                    teamId: 3,
                    state: { actionId: 'act-5' },
                }),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: undefined,
                    isTest: false,
                    distinctId: undefined,
                    format: 'signed',
                },
            },
            {
                name: 'parses the unsigned short code used for the SES tag',
                encoded: signer.generateShort({
                    functionId: 'fn-1',
                    id: 'inv-2',
                    teamId: 3,
                    parentRunId: 'batch-4',
                    state: { actionId: 'act-5' },
                    distinctId: 'user@example.com',
                }),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: 'batch-4',
                    isTest: false,
                    distinctId: undefined,
                    format: 'unsigned',
                },
            },
            {
                name: 'parses legacy 4-segment unsigned codes emitted before parentRunId existed',
                encoded: encodeRaw('fn-1:inv-2:3:act-5'),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: undefined,
                    isTest: false,
                    distinctId: undefined,
                    format: 'unsigned',
                },
            },
            {
                name: 'parses legacy 5-segment unsigned codes emitted before isTest/distinctId existed',
                encoded: encodeRaw('fn-1:inv-2:3:act-5:batch-4'),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: 'batch-4',
                    isTest: false,
                    distinctId: undefined,
                    format: 'unsigned',
                },
            },
            {
                name: 'parses legacy 6-segment codes with isTest at position 6 and no distinctId',
                encoded: encodeRaw('fn-1:inv-2:3:act-5:batch-4:1'),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: 'batch-4',
                    isTest: true,
                    distinctId: undefined,
                    format: 'unsigned',
                },
            },
            {
                name: 'ignores distinct_id on an unsigned (forged) code',
                encoded: encodeRaw('fn-1:inv-2:3:act-5:batch-4::attacker-distinct-id'),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: 'batch-4',
                    isTest: false,
                    distinctId: undefined,
                    format: 'unsigned',
                },
            },
            {
                name: 'roundtrips the workflow version alongside a colon-bearing distinctId',
                encoded: signer.generate(
                    {
                        functionId: 'fn-1',
                        id: 'inv-2',
                        teamId: 3,
                        state: { actionId: 'act-5' },
                        distinctId: 'urn:user:42',
                        workflowVersion: 3,
                    },
                    false,
                    true
                ),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: undefined,
                    isTest: false,
                    distinctId: 'urn:user:42',
                    workflowVersion: 3,
                    format: 'signed',
                },
            },
            {
                name: 'ignores a workflow version on an unsigned (forged) code',
                encoded: encodeRaw('v2:fn-1:inv-2:3:act-5:batch-4::9:'),
                expected: {
                    functionId: 'fn-1',
                    invocationId: 'inv-2',
                    teamId: '3',
                    actionId: 'act-5',
                    parentRunId: 'batch-4',
                    isTest: false,
                    distinctId: undefined,
                    workflowVersion: undefined,
                    format: 'unsigned',
                },
            },
            {
                name: 'returns null when the encoded string is empty',
                encoded: '',
                expected: null,
            },
        ])('$name', ({ encoded, expected }) => {
            expect(signer.parse(encoded)).toEqual(expected)
        })
    })

    describe('versioned payload rollout', () => {
        it('emits the marker so the version reaches the engagement webhook', () => {
            const code = signer.generate({ functionId: 'fn-1', id: 'inv-2', teamId: 3, workflowVersion: 3 })
            const decoded = Buffer.from(code.split('.')[0], 'base64').toString('utf8')

            expect(decoded.startsWith('v2:fn-1:')).toBe(true)
            expect(signer.parse(code)?.workflowVersion).toBe(3)
        })

        it('leaves the version empty for a send that has none, so hog functions are unchanged', () => {
            const code = signer.generate({ functionId: 'fn-1', id: 'inv-2', teamId: 3 })

            expect(signer.parse(code)?.workflowVersion).toBeUndefined()
        })
    })

    describe('signed tracking codes', () => {
        it('emits codes with a `.` separator when signing keys are configured', () => {
            const code = signer.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            expect(code).toContain('.')
        })

        it('does not sign the short code used for the SES tag', () => {
            const short = signer.generateShort({ functionId: 'fn', id: 'inv', teamId: 1 })
            expect(short).not.toContain('.')
            expect(signer.parse(short)?.format).toBe('unsigned')
        })

        it('rejects a signed code with a tampered payload', () => {
            const code = signer.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            const sig = code.split('.')[1]
            const tampered = `${encodeRaw('attacker:invX:1:::')}.${sig}`
            expect(signer.parse(tampered)).toBeNull()
        })

        it('rejects a signed code with a tampered signature', () => {
            const code = signer.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            const payload = code.split('.')[0]
            const badSig = 'A'.repeat(22)
            expect(signer.parse(`${payload}.${badSig}`)).toBeNull()
        })

        it('rejects a signed code with a malformed (wrong-length) signature', () => {
            const code = signer.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            const payload = code.split('.')[0]
            expect(signer.parse(`${payload}.short`)).toBeNull()
        })

        it('rejects a code with extra `.` segments appended', () => {
            const code = signer.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            expect(signer.parse(`${code}.junk`)).toBeNull()
        })

        it('rejects when no signing key matches', () => {
            const code = signer.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            const otherSigner = new EmailTrackingCodeSigner('a-completely-different-key-32-chr', TRACKING_URL)
            expect(otherSigner.parse(code)).toBeNull()
        })

        it('verifies against any key in the rotation list', () => {
            const oldSigner = new EmailTrackingCodeSigner('old-key-aaaaaaaaaaaaaaaaaaaaaaaa', TRACKING_URL)
            const code = oldSigner.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            const rotatedSigner = new EmailTrackingCodeSigner(
                'new-key-bbbbbbbbbbbbbbbbbbbbbbbb,old-key-aaaaaaaaaaaaaaaaaaaaaaaa',
                TRACKING_URL
            )
            expect(rotatedSigner.parse(code)?.format).toBe('signed')
        })

        it('trims whitespace around keys in the rotation list', () => {
            const signingSigner = new EmailTrackingCodeSigner('signing-key-cccccccccccccccccccc', TRACKING_URL)
            const code = signingSigner.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            const spacedSigner = new EmailTrackingCodeSigner(
                'other-key-dddddddddddddddddddddd, signing-key-cccccccccccccccccccc',
                TRACKING_URL
            )
            expect(spacedSigner.parse(code)?.format).toBe('signed')
        })

        it('fails closed instead of minting an unsigned code when no signing key is configured', () => {
            const unsignedSigner = new EmailTrackingCodeSigner('', TRACKING_URL)
            expect(() => unsignedSigner.generate({ functionId: 'fn', id: 'inv', teamId: 1 })).toThrow(
                /no signing key configured/
            )
        })
    })

    describe('message creation time header', () => {
        const messageId = '7d1f8e2a-1b2c-5d3e-8f4a-0b1c2d3e4f5a'
        const createdMs = Date.UTC(2026, 0, 2, 3, 4, 5, 678)

        it('verifies the creation time it signed for a message', () => {
            const value = signer.messageCreatedHeaderValue(messageId, createdMs)

            expect(signer.verifyMessageCreatedHeaderValue(messageId, value)).toEqual(createdMs)
        })

        it.each([
            ['a changed time', (value: string) => value.replace(String(createdMs), String(createdMs - 86_400_000))],
            ['a time signed for another message', () => signer.messageCreatedHeaderValue('another-message', createdMs)],
            ['no signature', () => String(createdMs)],
            ['a malformed value', () => 'not-a-time.abc'],
            ['no header', () => undefined],
        ])('takes no creation time from %s', (_name, tamper) => {
            const value = tamper(signer.messageCreatedHeaderValue(messageId, createdMs))

            expect(signer.verifyMessageCreatedHeaderValue(messageId, value)).toBeUndefined()
        })

        it('stays far inside the SES limit of 996 characters for a header name and value', () => {
            const value = signer.messageCreatedHeaderValue(messageId, Number.MAX_SAFE_INTEGER)

            expect(MESSAGE_CREATED_HEADER_NAME.length + value.length).toBeLessThanOrEqual(64)
        })
    })

    describe('mint metric', () => {
        const mintCount = async (format: string): Promise<number> => {
            const metric = await trackingCodeMintCounter.get()
            return metric.values.find((v) => v.labels.format === format)?.value ?? 0
        }

        it('counts a signed mint when a key is configured', async () => {
            const before = await mintCount('signed')
            new EmailTrackingCodeSigner(defaultConfig.ENCRYPTION_SALT_KEYS, TRACKING_URL).generate({
                functionId: 'fn',
                id: 'inv',
                teamId: 1,
            })
            expect(await mintCount('signed')).toBe(before + 1)
        })

        it('records an unsigned mint before failing closed when no key is configured', async () => {
            const before = await mintCount('unsigned')
            expect(() =>
                new EmailTrackingCodeSigner('', TRACKING_URL).generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            ).toThrow()
            expect(await mintCount('unsigned')).toBe(before + 1)
        })
    })

    describe('hasEmailSigningKey', () => {
        it.each([
            { name: 'a configured key', keys: 'a-signing-key-000000000000000000', expected: true },
            { name: 'a space-padded key in a rotation list', keys: 'first-key-0000, second-key-0000', expected: true },
            { name: 'an empty string', keys: '', expected: false },
            { name: 'whitespace and commas only', keys: '  , ', expected: false },
        ])('is $expected for $name', ({ keys, expected }) => {
            expect(hasEmailSigningKey(keys)).toBe(expected)
        })
    })
})
