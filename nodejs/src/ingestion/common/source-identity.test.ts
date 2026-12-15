import { MessageHeader } from 'node-rdkafka'

import { isOkResult } from '~/ingestion/framework/results'
import { createTestMessage } from '~/tests/helpers/kafka-message'

import {
    DeriveSourceIdInput,
    SOURCE_ID_HEADER,
    createSourceIdentityStep,
    deriveSourceId,
    getSourceIdHeader,
    resolveSourceIdForMessage,
} from './source-identity'

describe('source identity', () => {
    it('derives a stable identity from the original message coordinates', () => {
        expect(
            deriveSourceId({
                generation: 'gen-1',
                topic: 'clickhouse_events_json',
                partition: 7,
                offset: 123456789,
            })
        ).toBe('v1:gen-1:clickhouse_events_json:7:123456789')
    })

    it.each<[string, DeriveSourceIdInput]>([
        ['empty generation', { generation: '', topic: 'events', partition: 0, offset: 0 }],
        ['invalid generation', { generation: 'gen:1', topic: 'events', partition: 0, offset: 0 }],
        ['empty topic', { generation: 'gen-1', topic: '', partition: 0, offset: 0 }],
        ['negative partition', { generation: 'gen-1', topic: 'events', partition: -1, offset: 0 }],
        ['unsafe offset', { generation: 'gen-1', topic: 'events', partition: 0, offset: Number.MAX_SAFE_INTEGER + 1 }],
    ])('rejects %s', (_name, input) => {
        expect(deriveSourceId(input)).toBeNull()
    })

    it('preserves a carried identity when a message is redirected', () => {
        const sourceId = 'v1:gen-1:clickhouse_events_json:2:10'
        const message = createTestMessage({
            topic: 'clickhouse_events_overflow',
            headers: [{ [SOURCE_ID_HEADER]: Buffer.from(sourceId) }, { 'redirect-step': Buffer.from('overflow') }],
        })

        expect(resolveSourceIdForMessage(message, 'gen-2')).toBe(sourceId)
    })

    it('does not mint a new identity for a redirected message without one', () => {
        const message = createTestMessage({
            headers: [{ 'redirect-step': Buffer.from('overflow') }],
        })

        expect(resolveSourceIdForMessage(message, 'gen-1')).toBeNull()
    })

    it('rejects malformed carried identities instead of trusting them', () => {
        const message = createTestMessage({
            headers: [{ [SOURCE_ID_HEADER]: Buffer.from('v1:gen-1:events:not-a-partition:10') }],
        })

        expect(getSourceIdHeader(message.headers)).toBeNull()
        expect(resolveSourceIdForMessage(message, 'gen-1')).toBe('v1:gen-1:test-topic:5:100')
    })

    it('stamps the header once and leaves existing valid identities untouched', async () => {
        const step = createSourceIdentityStep('gen-1')
        const message = createTestMessage()
        const result = await step({ message })

        expect(getSourceIdHeader(message.headers)).toBe('v1:gen-1:test-topic:5:100')
        expect(isOkResult(result)).toBe(true)
        expect(message.headers?.filter((header: MessageHeader) => SOURCE_ID_HEADER in header)).toHaveLength(1)

        const carried = createTestMessage({
            headers: [{ [SOURCE_ID_HEADER]: Buffer.from('v1:gen-0:original:1:2') }],
        })
        await step({ message: carried })

        expect(getSourceIdHeader(carried.headers)).toBe('v1:gen-0:original:1:2')
        expect(carried.headers).toHaveLength(1)
    })

    it('does nothing when source identity generation is disabled', async () => {
        const step = createSourceIdentityStep('')
        const message = createTestMessage()
        await step({ message })

        expect(message.headers).toBeUndefined()
    })
})
