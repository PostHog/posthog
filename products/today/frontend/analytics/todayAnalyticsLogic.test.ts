import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { fileSystemEntryToAnalytics } from 'scenes/analytics/analyticsUtils'

import { getNavProductItems } from '~/layout/panel-layout/navbar/tabs/navProductItems'
import { projectTreeDataLogic } from '~/layout/panel-layout/ProjectTree/projectTreeDataLogic'
import defaultSidebarFixture from '~/mocks/fixtures/api/today_analytics_sidebar.json'
import { useMocks } from '~/mocks/jest'
import { recentItemsModel } from '~/models/recentItemsModel'
import { FileSystemEntry } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { DEFAULT_ANALYTICS_SIDEBAR } from './analyticsSidebarConfiguration'
import { DEFAULT_COLLAPSED_SECTIONS, todayAnalyticsLogic } from './todayAnalyticsLogic'
import { SIDEBAR_PAGES, isSidebarTargetShown } from './todayAnalyticsSidebarTargets'

describe('todayAnalyticsLogic', () => {
    afterEach(() => jest.restoreAllMocks())
    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team_id/task_channels/': [],
                '/api/projects/:team_id/canvases/': { results: [], next: null },
                '/api/projects/:team_id/notebooks/': { results: [], next: null },
                '/api/projects/:team_id/dashboards/': { results: [], next: null },
                '/api/projects/:team_id/insights/': { results: [], next: null },
                // Recents stay unloaded until a test loads them, so the saved list is what shows.
                '/api/projects/:team_id/file_system/': () => new Promise(() => {}),
                '/api/projects/:team_id/file_system_shortcut/': {
                    results: [{ id: 'sc-pinned', type: 'insight/trends', path: 'Retention', ref: 'i2' }],
                },
            },
        })
        localStorage.clear()
        initKeaTests()
        recentItemsModel.mount()
    })

    it('uses the default layout that the API mock serves', () => {
        expect(DEFAULT_ANALYTICS_SIDEBAR).toEqual(defaultSidebarFixture)
    })

    test.each([
        ['insights', {}, true],
        ['business_intelligence', {}, true],
        ['streamlit_apps', {}, false],
        ['streamlit_apps', { [FEATURE_FLAGS.STREAMLIT_APPS]: true }, true],
        ['engineering_analytics', {}, false],
        ['engineering_analytics', { [FEATURE_FLAGS.ENGINEERING_ANALYTICS]: true }, true],
        ['alerts', { [FEATURE_FLAGS.DATA_AREA]: true }, true],
        ['subscriptions', {}, true],
        ['subscriptions', { [FEATURE_FLAGS.DATA_AREA]: true }, false],
    ] as const)('shows the %s row with flags %o: %s', (page, flags, shown) => {
        expect(isSidebarTargetShown(SIDEBAR_PAGES[page], getNavProductItems(flags), flags)).toBe(shown)
    })

    it('starts with every section open, and remembers a toggled section', () => {
        const logic = todayAnalyticsLogic()
        logic.mount()
        expect(logic.values.collapsedSections).toEqual(DEFAULT_COLLAPSED_SECTIONS)
        expect(logic.values.collapsedSections).toEqual([])

        logic.actions.toggleSection('monitor')
        expect(logic.values.collapsedSections).toEqual(['monitor'])

        logic.unmount()
        const remounted = todayAnalyticsLogic()
        remounted.mount()
        expect(remounted.values.collapsedSections).toEqual(['monitor'])
    })

    it('lists recently viewed analytics up to the limit, leaving out pinned items, and clears them when the shared list loads empty', async () => {
        const logic = todayAnalyticsLogic()
        logic.mount()
        await expectLogic(projectTreeDataLogic).toDispatchActions(['loadShortcutsSuccess'])
        const row = (type: string, ref: string, name: string): FileSystemEntry =>
            ({ id: `fs-${ref}`, type, ref, path: `Unfiled/${name}`, meta: {} }) as FileSystemEntry

        await expectLogic(logic, () =>
            logic.actions.storeRecentAnalytics(
                [row('insight', 'i1', 'Signups'), row('insight', 'i2', 'Retention')].flatMap(
                    (entry) => fileSystemEntryToAnalytics(entry) ?? []
                )
            )
        )
            .toDispatchActions(['storeRecentAnalytics'])
            .toNotHaveDispatchedActions(['storeRecentAnalytics'])
        expect(logic.values.recentAnalytics.map((item) => item.name)).toEqual(['Signups'])

        recentItemsModel.actions.loadRecentsSuccess([
            row('insight', 'i1', 'Signups'),
            row('insight', 'i2', 'Retention'),
            row('feature_flag', 'f1', 'New nav'),
            row('dashboard', '7', 'Revenue'),
            row('dashboard', '8', 'Costs'),
        ])
        expect(logic.values.recentAnalytics.map((item) => [item.type, item.name])).toEqual([
            ['dashboard', 'Costs'],
            ['dashboard', 'Revenue'],
            ['insight', 'Signups'],
        ])

        recentItemsModel.actions.loadRecentsSuccess([])
        expect(logic.values.recentAnalytics).toEqual([])
    })

    // A move onto a folder with the same name merges the two, and a slash in a name would otherwise nest it.
    test.each([
        ['Growth', 'Marketing', ['fs-Growth -> Marketing'], null],
        ['Growth/Q4', 'Q4/Q1', ['fs-Growth-Q4 -> Growth/Q4\\/Q1'], null],
        ['Growth', 'Finance', [], 'A collection named “Finance” already exists. Choose another name.'],
        ['Growth', '  ', [], 'Enter a name for the collection.'],
        ['Growth', 'Unfiled', [], '“Unfiled” is a reserved name. Choose another name.'],
        ['Growth', 'Users', [], '“Users” is a reserved name. Choose another name.'],
        ['Growth/Q4', 'Unfiled', ['fs-Growth-Q4 -> Growth/Unfiled'], null],
        [
            'Growth',
            'Racing',
            ['fs-Growth -> Racing'],
            'A collection named “Racing” already exists. Choose another name.',
        ],
    ])('renames %s to %j', async (path, name, expectedMoves, expectedError) => {
        const folders = ['Growth', 'Finance', 'Growth/Q4']
        const moves: string[] = []
        useMocks({
            get: {
                '/api/projects/:team_id/file_system/': ({ request }) => {
                    const requested = new URL(request.url).searchParams.get('path')
                    return {
                        results: folders
                            .filter((folder) => folder === requested)
                            .map((folder) => ({
                                id: `fs-${folder.replaceAll('/', '-')}`,
                                path: folder,
                                type: 'folder',
                                meta: {},
                            })),
                        next: null,
                    }
                },
            },
            post: {
                '/api/projects/:team_id/file_system/:id/move/': async ({ params, request }) => {
                    const body = (await request.json()) as { new_path: string; reject_merge?: boolean }
                    expect(body.reject_merge).toBe(true)
                    moves.push(`${params.id} -> ${body.new_path}`)
                    if (body.new_path === 'Racing') {
                        return [409, { type: 'invalid_request', code: 'folder_exists', detail: 'Taken', attr: null }]
                    }
                    return { id: params.id, path: body.new_path }
                },
            },
        })
        const logic = todayAnalyticsLogic()
        logic.mount()
        logic.actions.openRenameFolder(path)

        await expectLogic(logic, () => logic.actions.renameFolder(path, name, 'menu')).toDispatchActions([
            expectedError ? 'folderRenameFailed' : 'folderRenamed',
        ])

        expect(moves).toEqual(expectedMoves)
        expect(logic.values.renameFolderError).toEqual(expectedError)
        expect(logic.values.renameFolderDialogPath).toEqual(expectedError ? path : null)
        expect(logic.values.renamingFolder).toBeNull()
    })

    it('ignores a second rename while the first is still saving', async () => {
        const moves: string[] = []
        useMocks({
            get: {
                '/api/projects/:team_id/file_system/': ({ request }) => {
                    const requested = new URL(request.url).searchParams.get('path')
                    return {
                        results:
                            requested === 'Growth'
                                ? [{ id: 'fs-Growth', path: 'Growth', type: 'folder', meta: {} }]
                                : [],
                        next: null,
                    }
                },
            },
            post: {
                '/api/projects/:team_id/file_system/:id/move/': async ({ params, request }) => {
                    const body = (await request.json()) as { new_path: string }
                    moves.push(`${params.id} -> ${body.new_path}`)
                    return { id: params.id, path: body.new_path }
                },
            },
        })
        const logic = todayAnalyticsLogic()
        logic.mount()

        await expectLogic(logic, () => {
            logic.actions.renameFolder('Growth', 'Marketing', 'title')
            logic.actions.renameFolder('Growth', 'Sales', 'title')
        }).toDispatchActions(['folderRenamed'])

        expect(moves).toEqual(['fs-Growth -> Marketing'])
        expect(logic.values.renamingFolder).toBeNull()
    })
})
