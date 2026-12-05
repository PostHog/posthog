import type { ImportStepItemApi, ProviderImportRunApi } from 'products/messaging/frontend/generated/api.schemas'

import { importedTestSenderTemplateId } from './importTestSenderLogic'

const run = (onTestSender: number, items: ImportStepItemApi[]): ProviderImportRunApi =>
    ({
        id: 'run-1',
        provider: 'customerio',
        status: 'completed',
        steps: [
            {
                key: 'transactional',
                label: 'Transactional messages',
                status: 'completed',
                counts: onTestSender
                    ? [{ key: 'on_test_sender', label: 'On the test sender', value: onTestSender }]
                    : [],
                items,
            },
        ],
    }) as unknown as ProviderImportRunApi

const item = (url: string | null, status: ImportStepItemApi['status'] = 'created'): ImportStepItemApi => ({
    label: url ?? 'No link',
    status,
    url,
    notes: [],
})

describe('importedTestSenderTemplateId', () => {
    test.each([
        [
            'the first created template on the test sender',
            2,
            [item(null, 'failed'), item('/workflows/library/templates/abc')],
            'abc',
        ],
        ['nothing when no template went on the test sender', 0, [item('/workflows/library/templates/abc')], null],
        ['nothing when the only template was skipped', 1, [item('/workflows/library/templates/abc', 'skipped')], null],
    ])('picks %s', (_, onTestSender, items, expected) => {
        expect(importedTestSenderTemplateId(run(onTestSender, items))).toEqual(expected)
    })
})
