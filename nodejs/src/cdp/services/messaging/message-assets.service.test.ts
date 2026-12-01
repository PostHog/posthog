import {
    CyclotronInvocationQueueParametersEmailType,
    CyclotronInvocationQueueParametersSendPushNotificationType,
} from '~/cdp/schema/cyclotron'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { parseJSON } from '~/common/utils/json-parse'

import { createExampleInvocation } from '../../_tests/fixtures'
import { CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult, MessageAssetRow } from '../../types'
import { MessageAssetsService } from './message-assets.service'

const buildOutputsMock = (): jest.Mocked<IngestionOutputs<'message_assets'>> =>
    ({ produce: jest.fn().mockResolvedValue(undefined) }) as unknown as jest.Mocked<IngestionOutputs<'message_assets'>>

const emailParams = (
    overrides: Partial<CyclotronInvocationQueueParametersEmailType> = {}
): CyclotronInvocationQueueParametersEmailType =>
    ({
        type: 'email',
        to: { email: 'recipient@example.com' },
        from: { integrationId: 1 },
        subject: 'Welcome aboard',
        text: 'plain text',
        html: '<p>Hello</p>',
        ...overrides,
    }) as CyclotronInvocationQueueParametersEmailType

const pushParams = (
    payloadOverrides: Record<string, unknown> = {}
): CyclotronInvocationQueueParametersSendPushNotificationType =>
    ({
        type: 'sendPushNotification',
        integrationIds: [1],
        distinctId: 'user-1',
        payload: {
            title: 'Your order shipped',
            body: 'Track it in the app',
            ...payloadOverrides,
        },
    }) as unknown as CyclotronInvocationQueueParametersSendPushNotificationType

const pushRecipient = { distinctId: 'user-1', personId: 'person-1' }

const invocationWithAction = (id: string, teamId = 7): CyclotronJobInvocationHogFunction => {
    const invocation = createExampleInvocation({ id, team_id: teamId })
    invocation.state.actionId = 'email-step'
    return invocation
}

const resultWith = (assets: MessageAssetRow[]): CyclotronJobInvocationResult =>
    ({
        messageAssets: assets,
    }) as unknown as CyclotronJobInvocationResult

const producedRowAt = (outputs: jest.Mocked<IngestionOutputs<'message_assets'>>, index: number): MessageAssetRow => {
    const call = outputs.produce.mock.calls[index]
    const value = (call[1] as { value: Buffer }).value
    return parseJSON(value.toString('utf8')) as MessageAssetRow
}

describe('MessageAssetsService', () => {
    let outputs: jest.Mocked<IngestionOutputs<'message_assets'>>
    let service: MessageAssetsService

    beforeEach(() => {
        jest.clearAllMocks()
        outputs = buildOutputsMock()
        service = new MessageAssetsService(outputs)
    })

    describe('buildRowForEmail', () => {
        it('returns a populated row for an in-workflow email step', () => {
            const invocation = invocationWithAction('flow-1', 7)

            const row = service.buildRowForEmail(invocation, emailParams())

            expect(row).not.toBeNull()
            expect(row!.team_id).toBe(7)
            expect(row!.function_id).toBe('flow-1')
            expect(row!.invocation_id).toBe(invocation.id)
            expect(row!.action_id).toBe('email-step')
            expect(row!.function_kind).toBe('hog_flow')
            expect(row!.kind).toBe('email')
            expect(row!.status).toBe('sent')
            expect(row!.recipient).toBe('recipient@example.com')
            expect(row!.subject).toBe('Welcome aboard')
            expect(row!.html).toBe('<p>Hello</p>')
        })

        it('returns null for a standalone email send (no action id — unretrievable from the Assets API)', () => {
            const invocation = createExampleInvocation({ id: 'fn-1', team_id: 3 })

            const row = service.buildRowForEmail(invocation, emailParams())

            expect(row).toBeNull()
        })

        it('wraps the text body in a <pre> when the email has no HTML, so plain-text sends still surface in the Assets tab', () => {
            const row = service.buildRowForEmail(
                invocationWithAction('flow-1'),
                emailParams({ html: '', text: 'hi <bob> & co' })
            )

            expect(row).not.toBeNull()
            expect(row!.html).toContain('<pre')
            expect(row!.html).toContain('hi &lt;bob&gt; &amp; co')
            expect(row!.html).not.toContain('hi <bob>')
        })

        it('returns null when both HTML and text bodies are empty', () => {
            const row = service.buildRowForEmail(invocationWithAction('flow-1'), emailParams({ html: '', text: '' }))

            expect(row).toBeNull()
        })

        it('substitutes a placeholder body when the rendered HTML exceeds the Kafka message-size budget', () => {
            const oversized = 'a'.repeat(5 * 1024 * 1024)

            const row = service.buildRowForEmail(invocationWithAction('flow-1'), emailParams({ html: oversized }))

            expect(row).not.toBeNull()
            expect(row!.html).not.toContain('a'.repeat(1024))
            expect(row!.html).toContain('Email too large to capture')
            expect(row!.recipient).toBe('recipient@example.com')
            expect(row!.subject).toBe('Welcome aboard')
        })

        it.each([
            {
                case: 'the template is marked sensitive',
                step: { template_uuid: 'template-1' },
                templateSensitive: true,
                send: undefined,
                stored: false,
            },
            {
                case: "the send is marked sensitive on a template that isn't",
                step: { template_uuid: 'template-1' },
                templateSensitive: false,
                send: { sensitive: true, tracking: { captureEngagement: true } },
                stored: false,
            },
            {
                case: 'the send is marked not sensitive on a template that is',
                step: { template_uuid: 'template-1' },
                templateSensitive: true,
                send: { sensitive: false, tracking: { captureEngagement: true } },
                stored: false,
            },
            {
                case: 'the send is marked not sensitive on a key without a template',
                step: { template_key: 'welcome' },
                templateSensitive: true,
                send: { sensitive: false, tracking: { captureEngagement: true } },
                stored: true,
            },
        ])('stores the body only when it may: $case', ({ step, templateSensitive, send, stored }) => {
            const invocation = invocationWithAction('flow-1')
            invocation.hogFunction.metadata = {
                message_category_type: 'transactional',
                sensitive: templateSensitive,
                ...step,
            }
            invocation.hogFunction.inputs = { email: { value: { subject: 'Your code is {{ variables.code }}' } } }
            invocation.state.send = send

            const row = service.buildRowForEmail(
                invocation,
                emailParams({
                    subject: 'Your code is 482913',
                    html: '<a href="https://example.com/reset?token=s3cret">Reset</a>',
                })
            )

            expect(row).toMatchObject({
                recipient: 'recipient@example.com',
                subject: stored ? 'Your code is 482913' : 'Your code is {{ variables.code }}',
                status: 'sent',
            })
            expect(row!.html.includes('s3cret')).toBe(stored)
            expect(row!.html.includes('Email body not stored')).toBe(!stored)
        })
    })

    describe('buildRowForPush', () => {
        it('names the person as the recipient, matching how email fills that column', () => {
            const row = service.buildRowForPush(
                invocationWithAction('flow-1', 7),
                pushParams(),
                ['Firebase', 'APNs'],
                pushRecipient
            )

            expect(row).not.toBeNull()
            expect(row!.kind).toBe('push')
            expect(row!.team_id).toBe(7)
            expect(row!.subject).toBe('Your order shipped')
            expect(row!.recipient).toBe(row!.distinct_id)
            expect(row!.recipient).not.toBe('Firebase, APNs')
            expect(row!.status).toBe('sent')
            expect(row!.html).toContain('Your order shipped')
            expect(row!.html).toContain('Track it in the app')
            expect(row!.html).not.toContain('Firebase')
        })

        it('captures nothing when the push reached no device', () => {
            const row = service.buildRowForPush(invocationWithAction('flow-1'), pushParams(), [], pushRecipient)

            expect(row).toBeNull()
        })

        it('renders the iOS subtitle, which the recipient sees as a second line', () => {
            const row = service.buildRowForPush(
                invocationWithAction('flow-1'),
                pushParams({ apns: { subtitle: 'Your account is ready' } }),
                ['APNs'],
                pushRecipient
            )

            expect(row!.html).toContain('Your account is ready')
        })

        it('keeps the custom data payload out of the stored preview', () => {
            const row = service.buildRowForPush(
                invocationWithAction('flow-1'),
                pushParams({ data: { internal_ref: 'super-secret-value' } }),
                ['Firebase'],
                pushRecipient
            )

            expect(row!.html).not.toContain('super-secret-value')
        })

        it('escapes notification content so a crafted title cannot inject markup into the viewer', () => {
            const row = service.buildRowForPush(
                invocationWithAction('flow-1'),
                pushParams({ title: '<img src=x onerror=alert(1)>' }),
                ['Firebase'],
                pushRecipient
            )

            expect(row!.html).not.toContain('<img src=x')
            expect(row!.html).toContain('&lt;img src=x')
        })

        it('keeps a placeholder instead of the content when the step is marked sensitive', () => {
            const invocation = invocationWithAction('flow-1')
            invocation.hogFunction.metadata = { sensitive: true }
            invocation.hogFunction.inputs = { title: { value: 'New message from {person.properties.name}' } }

            const row = service.buildRowForPush(
                invocation,
                pushParams({
                    title: 'New message from Ada',
                    body: 'meet me at 6',
                    image: 'https://example.com/private.png',
                    apns: { subtitle: 'Private chat' },
                }),
                ['APNs'],
                pushRecipient
            )

            expect(row).toMatchObject({ kind: 'push', subject: 'New message from {person.properties.name}' })
            expect(row!.html).toContain('Notification content not stored')
            for (const value of ['Ada', 'meet me at 6', 'private.png', 'Private chat']) {
                expect(row!.html).not.toContain(value)
            }
        })

        it('returns null for a push sent outside a workflow step, which the Assets API cannot retrieve', () => {
            const invocation = invocationWithAction('flow-1')
            invocation.state.actionId = undefined

            expect(service.buildRowForPush(invocation, pushParams(), ['Firebase'], pushRecipient)).toBeNull()
        })
    })

    describe('queueInvocationResults + flush', () => {
        it('does not produce anything until flush is called', () => {
            const row = service.buildRowForEmail(invocationWithAction('flow-1'), emailParams())!

            service.queueInvocationResults([resultWith([row])])

            expect(outputs.produce).not.toHaveBeenCalled()
        })

        it('bulk-produces every queued row on flush', async () => {
            const row1 = service.buildRowForEmail(invocationWithAction('flow-1'), emailParams())!
            const row2 = service.buildRowForEmail(invocationWithAction('flow-2'), emailParams({ subject: 'Second' }))!

            service.queueInvocationResults([resultWith([row1]), resultWith([row2])])
            await service.flush()

            expect(outputs.produce).toHaveBeenCalledTimes(2)
            const subjects = [producedRowAt(outputs, 0).subject, producedRowAt(outputs, 1).subject].sort()
            expect(subjects).toEqual(['Second', 'Welcome aboard'])
        })

        it('partitions each row by invocation_id so retries collapse via the ReplacingMergeTree', async () => {
            const row = service.buildRowForEmail(invocationWithAction('flow-1'), emailParams())!

            service.queueInvocationResults([resultWith([row])])
            await service.flush()

            const key = (outputs.produce.mock.calls[0][1] as { key: Buffer }).key
            expect(key.toString('utf8')).toBe(row.invocation_id)
        })

        it('clears the buffer after a successful flush so a second flush is a no-op', async () => {
            const row = service.buildRowForEmail(invocationWithAction('flow-1'), emailParams())!
            service.queueInvocationResults([resultWith([row])])

            await service.flush()
            expect(outputs.produce).toHaveBeenCalledTimes(1)

            await service.flush()
            expect(outputs.produce).toHaveBeenCalledTimes(1)
        })

        it('skips results that carry an empty messageAssets array', async () => {
            service.queueInvocationResults([resultWith([]), resultWith([])])
            await service.flush()
            expect(outputs.produce).not.toHaveBeenCalled()
        })

        it('swallows broker failure so the CDP consumer keeps making progress', async () => {
            const row = service.buildRowForEmail(invocationWithAction('flow-1'), emailParams())!
            outputs.produce.mockRejectedValueOnce(new Error('kafka down'))

            service.queueInvocationResults([resultWith([row])])

            await expect(service.flush()).resolves.toBeUndefined()
        })

        it('drops the buffer on flush failure so the next flush does not retry the failed rows', async () => {
            const row = service.buildRowForEmail(invocationWithAction('flow-1'), emailParams())!
            outputs.produce.mockRejectedValueOnce(new Error('kafka down'))

            service.queueInvocationResults([resultWith([row])])
            await service.flush()

            await service.flush()
            expect(outputs.produce).toHaveBeenCalledTimes(1)
        })
    })
})
