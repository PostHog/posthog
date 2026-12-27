import { defaultConfig } from '~/common/config/config'

import {
    EmailTrackingCodeSigner,
    MESSAGE_CREATED_HEADER_NAME,
    emailLinkSigningKeys,
    hasEmailSigningKey,
    trackingCodeMintCounter,
} from './tracking-code'

const TRACKING_URL = 'http://localhost:8010'

// Hand-encode a raw payload the same way the signer does, so we can test
// pre-fix legacy/forged shapes without pulling in the generator.
const encodeRaw = (payload: string): string =>
    Buffer.from(payload, 'utf8').toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')

describe('email tracking code', () => {
    // Runs with ENCRYPTION_SALT_KEYS set in the test env, so codes are signed by default.
    const signer = new EmailTrackingCodeSigner(defaultConfig.ENCRYPTION_SALT_KEYS, TRACKING_URL)

    describe('parse', () => {
        it.each([
            {
                // Generated codes are signed in the test env (ENCRYPTION_SALT_KEYS is set).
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
                // isTest sits after actionId/parentRunId, so it must survive both being empty.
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
                // The short code (SES tag carrier) is never signed and omits distinctId/isTest.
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
                // Webhooks for emails already in flight when the fix deploys must still parse.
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
                // Deployed master codes carry isTest at position 6 and no distinctId — must keep parsing.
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
                // Security: a forged UNSIGNED code carrying a distinct_id must NOT be trusted —
                // distinct_id is only honored from signed codes, so this one parses with no distinctId.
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
                // The version sits immediately before the greedy distinctId tail, so a distinctId
                // containing colons is where an off-by-one in the split would surface — either the
                // version leaks into distinctId or distinctId loses its leading segment.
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
                // Security: same rule as distinct_id above — a version is only honored from a signed
                // code, so a forged one can't pin another version's engagement metrics onto a chosen
                // version. The unsigned tag carrier never mints a version, so nothing legitimate is lost.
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
            // The marker carries the sending version to an open, click or bounce arriving days later.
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
            // Mint a different payload but reuse the original signature.
            const tampered = `${encodeRaw('attacker:invX:1:::')}.${sig}`
            expect(signer.parse(tampered)).toBeNull()
        })

        it('rejects a signed code with a tampered signature', () => {
            const code = signer.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            const payload = code.split('.')[0]
            // 16 raw bytes -> 22 base64url chars
            const badSig = 'A'.repeat(22)
            expect(signer.parse(`${payload}.${badSig}`)).toBeNull()
        })

        it('rejects a signed code with a malformed (wrong-length) signature', () => {
            const code = signer.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            const payload = code.split('.')[0]
            expect(signer.parse(`${payload}.short`)).toBeNull()
        })

        it('rejects a code with extra `.` segments appended', () => {
            // Both payload and signature are base64url (no dots), so a legitimate signed code
            // is structurally exactly `<payload>.<signature>`. Anything else is malformed.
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
            // Rotation: new key first, old key kept for the verification grace period.
            const rotatedSigner = new EmailTrackingCodeSigner(
                'new-key-bbbbbbbbbbbbbbbbbbbbbbbb,old-key-aaaaaaaaaaaaaaaaaaaaaaaa',
                TRACKING_URL
            )
            expect(rotatedSigner.parse(code)?.format).toBe('signed')
        })

        it('signs with the link ring alone once it is set, and falls back to the salt keys only while it is unset', () => {
            const oldSaltKey = 'salt-key-eeeeeeeeeeeeeeeeeeeeeee'
            const newSaltKey = 'salt-key-ggggggggggggggggggggggg'
            const linkKey = 'link-key-fffffffffffffffffffffff'
            const invocation = { functionId: 'fn', id: 'inv', teamId: 1 }
            const signedWith = (keys: string): string =>
                new EmailTrackingCodeSigner(keys, TRACKING_URL).generate(invocation)
            // The ring is seeded with the old salt key, and the salt keys have since rotated.
            const signer = new EmailTrackingCodeSigner(
                emailLinkSigningKeys(`${linkKey},${oldSaltKey}`, newSaltKey),
                TRACKING_URL
            )

            expect(new EmailTrackingCodeSigner(linkKey, TRACKING_URL).parse(signer.generate(invocation))).not.toBeNull()
            expect(signer.parse(signedWith(oldSaltKey))).not.toBeNull()
            expect(signer.parse(signedWith(newSaltKey))).toBeNull()
            const unsetRing = new EmailTrackingCodeSigner(emailLinkSigningKeys(' , ', newSaltKey), TRACKING_URL)
            expect(
                new EmailTrackingCodeSigner(newSaltKey, TRACKING_URL).parse(unsetRing.generate(invocation))
            ).not.toBeNull()
        })

        it('trims whitespace around keys in the rotation list', () => {
            const signingSigner = new EmailTrackingCodeSigner('signing-key-cccccccccccccccccccc', TRACKING_URL)
            const code = signingSigner.generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            // Same keys, but configured with a space after the comma — must still verify.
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

        // Fail-closed still records the attempt before throwing, so a bypassed boot guard stays attributable.
        it('records an unsigned mint before failing closed when no key is configured', async () => {
            const before = await mintCount('unsigned')
            expect(() =>
                new EmailTrackingCodeSigner('', TRACKING_URL).generate({ functionId: 'fn', id: 'inv', teamId: 1 })
            ).toThrow()
            expect(await mintCount('unsigned')).toBe(before + 1)
        })
    })

    describe('hasEmailSigningKey', () => {
        // Guards the boot-time check: a whitespace/comma-only value must read as "no key" so a keyless
        // email deployment refuses to start, while a real (possibly space-padded) key reads as present.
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
