import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'
import { actionsLogic } from '~/toolbar/shared/actions/actionsLogic'
import { toolbarConfigLogic } from '~/toolbar/shared/toolbarConfigLogic'
import { withStoredSession } from '~/toolbar/shared/toolbarTestSession'
import { AccessControlLevel, ActionType } from '~/types'

const unsortedActions: ActionType[] = [
    {
        name: 'zoo',
        created_at: '',
        created_by: null,
        id: 1,
        pinned_at: null,
        user_access_level: AccessControlLevel.Editor,
    },
    {
        name: 'middle',
        created_at: '',
        created_by: null,
        id: 2,
        pinned_at: null,
        user_access_level: AccessControlLevel.Editor,
    },
    {
        name: 'begin',
        created_at: '',
        created_by: null,
        id: 3,
        pinned_at: null,
        user_access_level: AccessControlLevel.Editor,
    },
]
const apiJson = { results: unsortedActions }

// The toolbar calls `global.fetch` directly (not the app api client / MSW). Reassign the mock per
// test in beforeEach — the MSW jest harness installs its own `global.fetch` in a global beforeAll,
// which runs after this module loads and would otherwise clobber a top-level assignment.
const installFetchMock = (): void => {
    global.fetch = jest.fn(() =>
        Promise.resolve({
            ok: true,
            json: () => Promise.resolve(apiJson),
        } as any as Response)
    )
}

describe('toolbar actionsLogic', () => {
    let logic: ReturnType<typeof actionsLogic.build>

    beforeEach(() => {
        installFetchMock()
        initKeaTests()
        toolbarConfigLogic
            .build(
                withStoredSession({ apiURL: 'http://localhost', accessToken: 'test-token', teamId: 2, projectId: 1 })
            )
            .mount()
        logic = actionsLogic()
        logic.mount()
    })

    it('has expected defaults', () => {
        expectLogic(logic).toMatchValues({
            sortedActions: [],
            searchTerm: '',
            allActions: [],
            actionCount: 0,
        })
    })

    it('can get actions', async () => {
        await expectLogic(logic, () => {
            logic.actions.getActions()
        })
            .delay(0)
            .toMatchValues({
                sortedActions: [
                    {
                        created_at: '',
                        created_by: null,
                        id: 3,
                        name: 'begin',
                        pinned_at: null,
                        user_access_level: AccessControlLevel.Editor,
                    },
                    {
                        created_at: '',
                        created_by: null,
                        id: 2,
                        name: 'middle',
                        pinned_at: null,
                        user_access_level: AccessControlLevel.Editor,
                    },
                    {
                        created_at: '',
                        created_by: null,
                        id: 1,
                        name: 'zoo',
                        pinned_at: null,
                        user_access_level: AccessControlLevel.Editor,
                    },
                ],
                actionCount: 3,
                allActions: apiJson.results,
            })
    })

    it('can filter the actions', async () => {
        await expectLogic(logic, () => {
            logic.actions.getActions()
            logic.actions.setSearchTerm('i')
        })
            .delay(0)
            .toMatchValues({
                sortedActions: [
                    {
                        created_at: '',
                        created_by: null,
                        id: 3,
                        name: 'begin',
                        pinned_at: null,
                        user_access_level: AccessControlLevel.Editor,
                    },
                    {
                        created_at: '',
                        created_by: null,
                        id: 2,
                        name: 'middle',
                        pinned_at: null,
                        user_access_level: AccessControlLevel.Editor,
                    },
                ],
            })
    })
})
