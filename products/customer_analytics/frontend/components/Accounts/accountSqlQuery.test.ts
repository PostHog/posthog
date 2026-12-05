import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { NodeKind } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import type { CustomPropertyDefinitionApi, CustomPropertyValueApi } from '../../generated/api.schemas'
import {
    createAccountSqlQueryNode,
    createCustomPropertyPlaceholders,
    createCustomPropertyPlaceholderValues,
    getAccountSqlQueryConfigError,
} from './accountSqlQuery'
import cases from './accountSqlQuery.test.json'

describe('createAccountSqlQueryNode', () => {
    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.CUSTOMER_ANALYTICS_SQL_CUSTOM_PROPERTY_PLACEHOLDERS]: true,
        })
    })

    const connectionId = '11111111-1111-4111-8111-111111111111'
    const scopedQuery = 'select * from example_engagements where org_id = {account_external_id}'

    it.each([undefined, connectionId])('keeps the selected source and binds each account for %s', async (sourceId) => {
        for (const externalId of ['example-org-one', "example-org-'two"]) {
            const result = await createAccountSqlQueryNode(scopedQuery, externalId, sourceId)
            expect(result.kind === 'ready' && result.node.source).toEqual({
                kind: NodeKind.HogQLQuery,
                query: scopedQuery,
                ...(sourceId ? { connectionId: sourceId } : {}),
                values: { account_external_id: externalId },
                tags: expect.any(Object),
            })
            expect(await getAccountSqlQueryConfigError({ query: scopedQuery, connectionId: sourceId })).toBeUndefined()
        }
    })

    it.each([null, false, 123, '', 'not-a-connection', [], { id: connectionId }].map((sourceId) => ({ sourceId })))(
        'blocks an invalid saved connection $sourceId without falling back to the warehouse',
        async ({ sourceId }) => {
            expect(await getAccountSqlQueryConfigError({ query: scopedQuery, connectionId: sourceId })).toContain(
                'invalid connection'
            )
            expect(await createAccountSqlQueryNode(scopedQuery, 'example-org', sourceId)).toEqual({
                kind: 'invalid',
                message: expect.stringContaining('invalid connection'),
            })
        }
    )

    it.each(cases)('validates the editor config for $name with the parsed filter', async ({ query, valid }) => {
        expect(await getAccountSqlQueryConfigError({ query })).toEqual(valid ? undefined : expect.any(String))
    })

    it('rejects custom property placeholders in the editor config while their flag is off', async () => {
        featureFlagLogic.actions.setFeatureFlags([], {})
        const query = 'select * from deals where org_id = {account_external_id}'

        expect(await getAccountSqlQueryConfigError({ query })).toBeUndefined()
        expect(await getAccountSqlQueryConfigError({ query: `${query} and arr > {custom_arr}` })).toEqual(
            expect.any(String)
        )
    })
    it.each(cases.filter(({ valid }) => valid))('runs $name with the current account value', async ({ query }) => {
        const result = await createAccountSqlQueryNode(query, "org-'123", undefined, { custom_arr: 1200 })
        expect(result.kind === 'ready' && result.node.source).toMatchObject({
            kind: NodeKind.HogQLQuery,
            query,
            values: { account_external_id: "org-'123" },
        })
    })

    it.each([
        ...cases.filter(({ valid }) => !valid).map(({ name, query }) => [name, query, 'org-123']),
        ['a blank query', '  ', 'org-123'],
        ['an account without an external ID', 'select {account_external_id}', ' '],
        ['invalid SQL', 'select * from engagements where', 'org-123'],
    ])('returns no query for %s', async (_, query, externalId) => {
        expect(await createAccountSqlQueryNode(query, externalId)).toEqual({
            kind: 'invalid',
            message: expect.any(String),
        })
    })

    describe('custom property placeholders', () => {
        const query = 'select * from deals where org_id = {account_external_id} and arr > {custom_arr}'

        it.each([
            ['a value', { custom_arr: 1200, custom_plan: 'Enterprise' }, { custom_arr: 1200 }],
            ['no value', { custom_arr: null }, { custom_arr: null }],
        ])('binds only the properties the query uses when the account has %s', async (_, values, expected) => {
            const result = await createAccountSqlQueryNode(query, 'org-123', undefined, values)

            expect(result).toMatchObject({ kind: 'ready', boundCustomPropertyValues: expect.any(Object) })
            expect(result.kind === 'ready' && result.node.source).toEqual(
                expect.objectContaining({ values: { account_external_id: 'org-123', ...expected } })
            )
        })

        it('waits for custom property values before building the query', async () => {
            expect(await createAccountSqlQueryNode(query, 'org-123')).toEqual({ kind: 'needs-custom-property-values' })
        })

        it('names a placeholder that matches no custom property', async () => {
            expect(await createAccountSqlQueryNode(query, 'org-123', undefined, { custom_plan: 'Enterprise' })).toEqual(
                {
                    kind: 'invalid',
                    message: expect.stringContaining('{custom_arr}'),
                }
            )
        })
    })
})

describe('custom property placeholder values', () => {
    const createDefinition = (id: string, name: string, key: string | null): CustomPropertyDefinitionApi =>
        ({ id, name, key }) as CustomPropertyDefinitionApi
    const definitions = [
        createDefinition('plan', 'Plan', 'plan'),
        createDefinition('arr', 'ARR', 'arr'),
        createDefinition('created-during-deploy', 'Created during deploy', null),
    ]
    const values = [{ definition_id: 'arr', value: 1200 }] as CustomPropertyValueApi[]

    it('maps every keyed property to its value, or null when the account has none', () => {
        expect(createCustomPropertyPlaceholderValues(definitions, values)).toEqual({
            custom_plan: null,
            custom_arr: 1200,
        })
    })

    it('lists keyed properties for the editor by name with the account value as the preview', () => {
        expect(createCustomPropertyPlaceholders(definitions, values)).toEqual([
            { name: 'custom_arr', description: 'ARR', previewValue: 1200 },
            { name: 'custom_plan', description: 'Plan', previewValue: '' },
        ])
    })
})
