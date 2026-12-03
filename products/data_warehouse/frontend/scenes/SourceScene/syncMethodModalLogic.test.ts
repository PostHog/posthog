import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import api from 'lib/api'
import { ApiError } from 'lib/api-error'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { initKeaTests } from '~/test/init'
import { ExternalDataSourceSchema } from '~/types'

import { syncMethodModalLogic } from './syncMethodModalLogic'

jest.mock('lib/api')

const MESSAGE = 'Could not connect to the database.'

describe('syncMethodModalLogic', () => {
    let logic: ReturnType<typeof syncMethodModalLogic.build>

    beforeEach(() => {
        initKeaTests()
        logic = syncMethodModalLogic({ schema: { id: 'schema-1' } as ExternalDataSourceSchema })
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        jest.restoreAllMocks()
    })

    it.each([
        ['a database the user must make reachable', 400, false],
        ['a server error', 500, true],
    ])(
        'when loading the sync methods fails for %s, reports only when the cause is ours',
        async (_, status, reported) => {
            const error = new ApiError(MESSAGE, status, undefined, { detail: MESSAGE })
            jest.spyOn(api.externalDataSchemas, 'incremental_fields').mockRejectedValue(error)
            const captureSpy = jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as any)
            const errorToastSpy = jest.spyOn(lemonToast, 'error')

            logic.actions.loadSchemaIncrementalFields('schema-1')
            await expectLogic(logic).toDispatchActions(['loadSchemaIncrementalFieldsFailure']).toFinishAllListeners()

            expect(captureSpy.mock.calls.filter(([captured]) => captured === error)).toHaveLength(reported ? 1 : 0)
            expect(errorToastSpy.mock.calls.map(([toast]) => toast)).toEqual(
                reported ? [MESSAGE, `Load schema incremental fields failed: ${MESSAGE}`] : [MESSAGE]
            )
        }
    )
})
