import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { accountPropertyDataLogic } from '../../scenes/CustomerAnalyticsAccountScene/accountPropertyDataLogic'
import { accountSidebarConfigLogic } from '../../scenes/CustomerAnalyticsAccountScene/accountSidebarConfigLogic'
import { accountSqlQueryLogic } from './accountSqlQueryLogic'

let mockParseGate: Promise<void> | null = null
jest.mock('lib/monaco/hogqlParser', () => {
    const actual = jest.requireActual('lib/monaco/hogqlParser')
    return {
        ...actual,
        parseSelectAst: async (query: string) => {
            await mockParseGate
            return actual.parseSelectAst(query)
        },
    }
})

function getSource(logic: ReturnType<typeof accountSqlQueryLogic.build>): unknown {
    const result = logic.values.queryResult
    return result?.kind === 'ready' ? result.node.source : null
}

describe('accountSqlQueryLogic', () => {
    const props = {
        projectId: 1,
        accountId: 'account-one',
        externalId: 'org-one',
        instanceId: 'first-tile',
        query: 'select * from engagements where org_id = {account_external_id}',
    }
    let accountValue: number

    beforeEach(() => {
        initKeaTests()
        mockParseGate = null
        accountValue = 1200
        useMocks({
            get: {
                '/api/projects/:team_id/user_customer_analytics_config/@me/': { pinned_properties: [] },
                '/api/projects/:team_id/account_relationship_definitions/': { count: 0, results: [] },
                '/api/projects/:team_id/custom_property_definitions/': {
                    count: 1,
                    results: [{ id: 'arr', name: 'ARR', key: 'arr', target_type: 'account' }],
                },
                '/api/projects/:project_id/accounts/:account_id/custom_property_values/': () => [
                    200,
                    [{ definition_id: 'arr', value: accountValue }],
                ],
                '/api/projects/:project_id/accounts/:account_id/relationships/': [],
            },
        })
    })

    it('keeps two tiles independent when one changes to an invalid query', async () => {
        const first = accountSqlQueryLogic(props)
        const second = accountSqlQueryLogic({ ...props, instanceId: 'second-tile' })
        await expectLogic(first, () => {
            first.mount()
        }).toFinishAllListeners()
        await expectLogic(second, () => {
            second.mount()
        }).toFinishAllListeners()
        expect(getSource(first)).not.toBeNull()
        expect(getSource(second)).not.toBeNull()

        await expectLogic(first, () => {
            accountSqlQueryLogic({ ...props, query: 'select * from engagements' })
        }).toFinishAllListeners()

        expect(first.values.queryResult?.kind).toBe('invalid')
        expect(getSource(second)).toMatchObject({ query: props.query })
    })

    it('discards an earlier parse when the query changes before it finishes', async () => {
        const logic = accountSqlQueryLogic(props)
        await expectLogic(logic, () => {
            logic.mount()
            accountSqlQueryLogic({ ...props, query: 'select * from engagements' })
        }).toFinishAllListeners()

        expect(logic.values.queryResult?.kind).toBe('invalid')
        expect(logic.values.queryResultLoading).toBe(false)
    })

    it('reloads equal SQL on a different source without changing another tile', async () => {
        const connectionId = '11111111-1111-4111-8111-111111111111'
        const first = accountSqlQueryLogic(props)
        const second = accountSqlQueryLogic({ ...props, instanceId: 'second-tile' })
        await expectLogic(first, () => {
            first.mount()
        }).toFinishAllListeners()
        await expectLogic(second, () => {
            second.mount()
        }).toFinishAllListeners()
        const originalKey = first.values.queryKey
        const secondKey = second.values.queryKey
        expect(originalKey).not.toBe(secondKey)

        await expectLogic(first, () => {
            accountSqlQueryLogic({ ...props, connectionId })
        }).toFinishAllListeners()
        expect(getSource(first)).toMatchObject({
            connectionId,
            query: props.query,
            values: { account_external_id: props.externalId },
        })
        expect(getSource(second)).not.toHaveProperty('connectionId')
        expect(first.values.queryKey).not.toBe(originalKey)
        expect(second.values.queryKey).toBe(secondKey)
        const connectionKey = first.values.queryKey

        await expectLogic(first, () => {
            accountSqlQueryLogic({ ...props, connectionId: undefined })
        }).toFinishAllListeners()
        expect(getSource(first)).not.toHaveProperty('connectionId')
        expect(first.values.queryKey).not.toBe(connectionKey)
    })

    it('discards a pending source when the saved connection becomes invalid', async () => {
        const logic = accountSqlQueryLogic(props)
        await expectLogic(logic, () => {
            logic.mount()
            accountSqlQueryLogic({ ...props, connectionId: 123 })
        }).toFinishAllListeners()
        expect(logic.values.queryResult?.kind).toBe('invalid')
    })

    it('binds the account custom property value once it loads, and again after it changes', async () => {
        const logic = accountSqlQueryLogic({ ...props, query: `${props.query} and arr > {custom_arr}` })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadPropertyDataSuccess', 'loadQueryResultSuccess'])
        await expectLogic(logic).toFinishAllListeners()
        expect(getSource(logic)).toMatchObject({ values: { account_external_id: 'org-one', custom_arr: 1200 } })

        accountValue = 5000
        await expectLogic(logic, () => {
            accountPropertyDataLogic({ projectId: 1, accountId: 'account-one' }).actions.loadPropertyData()
        })
            .toDispatchActions(['loadPropertyDataSuccess', 'loadQueryResultSuccess'])
            .toFinishAllListeners()
        expect(getSource(logic)).toMatchObject({ values: { custom_arr: 5000 } })
        const boundKey = logic.values.queryKey

        await expectLogic(logic, () => {
            accountPropertyDataLogic({ projectId: 1, accountId: 'account-one' }).actions.loadPropertyData()
        })
            .toDispatchActions(['loadPropertyDataSuccess'])
            .toFinishAllListeners()
        expect(logic.values.queryKey).toBe(boundKey)
    })

    it('rebinds a value that changes while the first parse is still loading the parser', async () => {
        const propertyData = accountPropertyDataLogic({ projectId: 1, accountId: 'account-one' })
        const sidebarConfig = accountSidebarConfigLogic({ projectId: 1 })
        propertyData.mount()
        sidebarConfig.mount()
        await expectLogic(sidebarConfig, () => {
            sidebarConfig.actions.loadAvailableDefinitions()
        }).toDispatchActions(['loadAvailableDefinitionsSuccess'])
        await expectLogic(propertyData, () => {
            propertyData.actions.loadPropertyData()
        }).toDispatchActions(['loadPropertyDataSuccess'])
        let releaseParse = (): void => {}
        mockParseGate = new Promise((resolve) => {
            releaseParse = resolve
        })
        const logic = accountSqlQueryLogic({ ...props, query: `${props.query} and arr > {custom_arr}` })
        logic.mount()

        accountValue = 5000
        propertyData.actions.loadPropertyData()
        await expectLogic(logic).toDispatchActions(['loadPropertyDataSuccess'])
        releaseParse()

        await expectLogic(logic).toFinishAllListeners()
        expect(getSource(logic)).toMatchObject({ values: { custom_arr: 5000 } })
    })

    it('builds the query when custom property values load while the parser is still loading', async () => {
        let releaseParse = (): void => {}
        mockParseGate = new Promise((resolve) => {
            releaseParse = resolve
        })
        const logic = accountSqlQueryLogic({ ...props, query: `${props.query} and arr > {custom_arr}` })
        logic.mount()
        accountPropertyDataLogic({ projectId: 1, accountId: 'account-one' }).actions.loadPropertyData()
        await expectLogic(logic).toDispatchActionsInAnyOrder([
            'loadAvailableDefinitionsSuccess',
            'loadPropertyDataSuccess',
        ])

        releaseParse()

        await expectLogic(logic).toDispatchActions(['loadQueryResultSuccess']).toFinishAllListeners()
        expect(getSource(logic)).toMatchObject({ values: { custom_arr: 1200 } })
    })
})
