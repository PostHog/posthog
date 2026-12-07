import { router } from 'kea-router'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import { catalogTablesLogic } from './catalogTablesLogic'
import { certificationsLogic } from './certificationsLogic'
import { SECTION_VIEWED_EVENT, dataCatalogSceneLogic } from './dataCatalogSceneLogic'

describe('dataCatalogSceneLogic', () => {
    let logic: ReturnType<typeof dataCatalogSceneLogic.build>
    let tablesLogic: ReturnType<typeof catalogTablesLogic.build> | undefined

    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team_id/data_quality_checks/': { results: [], count: 0 },
                '/api/projects/:team_id/data_quality_checks/health/': [],
                '/api/projects/:team_id/data_quality_checks/schedules/': [],
                '/api/projects/:team_id/data_quality_checks/subjects/': [],
                '/api/projects/:team_id/data_catalog/certifications/': { results: [], count: 0 },
                '/api/projects/:team_id/data_modeling_nodes/': { results: [], count: 0 },
                '/api/projects/:team_id/data_modeling_edges/': { results: [], count: 0 },
                '/api/projects/:team_id/warehouse_saved_queries/': { results: [], count: 0 },
            },
            post: {
                '/api/projects/:team_id/query/:query_kind/': { tables: {}, joins: [] },
            },
        })
        // Feature flags persist in local storage, so clear it to start each test with no flags.
        window.localStorage.clear()
        initKeaTests()
        tablesLogic = undefined
    })

    afterEach(() => {
        tablesLogic?.unmount()
        logic?.unmount()
        jest.restoreAllMocks()
    })

    it.each([
        ['/data-catalog?tab=certifications', 'proposed', ''],
        ['/data-catalog?tab=certifications&table=orders', 'any', 'orders'],
        ['/data-catalog?tab=tables&filter=proposed', 'proposed', ''],
    ])('the Tables tab opened from %s shows the %s trust filter', async (path, expectedTrust, expectedSearch) => {
        router.actions.push(path)
        logic = dataCatalogSceneLogic()
        logic.mount()

        tablesLogic = catalogTablesLogic()
        tablesLogic.mount()
        await expectLogic(tablesLogic).toFinishAllListeners()

        expect(logic.values.activeTab).toEqual('tables')
        expect(tablesLogic.values.filters.trust).toEqual(expectedTrust)
        expect(tablesLogic.values.search).toEqual(expectedSearch)
        expect(router.values.searchParams).toEqual({ tab: 'tables' })
    })

    it.each([
        ['usage', [FEATURE_FLAGS.DATA_MODELING_USAGE], 'usage'],
        ['usage', [], 'overview'],
        ['governance', [FEATURE_FLAGS.DATA_CATALOG_USAGE], 'governance'],
        ['governance', [], 'overview'],
        ['suggestions', [FEATURE_FLAGS.WAREHOUSE_SUGGESTIONS], 'suggestions'],
    ])(
        'opens a %s link that arrives before the flags only when its flags are on (flags: %j)',
        async (tab, flags, expectedTab) => {
            featureFlagLogic.actions.setFeatureFlags([], {})
            logic = dataCatalogSceneLogic()
            logic.mount()
            router.actions.push(urls.dataCatalog(tab))
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.activeTab).toBe('overview')

            featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.activeTab).toBe(expectedTab)
        }
    )

    it('keeps certificationsLogic mounted after a section that used it unmounts', async () => {
        logic = dataCatalogSceneLogic()
        logic.mount()
        const unmountSection = certificationsLogic.mount()
        unmountSection()
        await expectLogic(logic).toFinishAllListeners()

        expect(certificationsLogic.isMounted()).toBe(true)
    })

    it.each([
        [
            'flags before the URL',
            [],
            ['/data-catalog', '/data-catalog?tab=tables', '/data-catalog?tab=tables&filter=proposed'],
            null,
            [
                ['overview', 'restructured'],
                ['tables', 'restructured'],
            ],
        ],
        ['flags that arrive after the URL', null, ['/data-catalog'], [], [['overview', 'restructured']]],
    ])('reports each section view once (%s)', async (_, flagsBefore, paths, flagsAfter, expected) => {
        const capture = jest.spyOn(posthog, 'capture').mockImplementation()
        const setFlags = (flags: string[]): void =>
            featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        if (flagsBefore) {
            setFlags(flagsBefore)
        }
        router.actions.push(paths[0])
        logic = dataCatalogSceneLogic()
        logic.mount()
        for (const path of paths.slice(1)) {
            router.actions.push(path)
        }
        if (flagsAfter) {
            setFlags(flagsAfter)
        }
        await expectLogic(logic).toFinishAllListeners()

        const views = capture.mock.calls
            .filter(([event]) => event === SECTION_VIEWED_EVENT)
            .map(([, properties]) => [properties?.section, properties?.layout])
        expect(views).toEqual(expected)
    })
})
