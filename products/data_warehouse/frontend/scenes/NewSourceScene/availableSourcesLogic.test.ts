import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { initKeaTests } from '~/test/init'

import { availableSourcesLogic } from './availableSourcesLogic'

jest.mock('lib/api')

describe('availableSourcesLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    it.each([
        [403, true],
        [500, false],
    ])('marks a %s from the wizard endpoint as forbidden: %s', async (status, forbidden) => {
        jest.spyOn(api.externalDataSources, 'wizard').mockRejectedValue({ status })

        const logic = availableSourcesLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({
            availableSources: null,
            availableSourcesLoading: false,
            availableSourcesForbidden: forbidden,
        })
        logic.unmount()
    })

    it('clears forbidden when a later load succeeds', async () => {
        jest.spyOn(api.externalDataSources, 'wizard').mockRejectedValueOnce({ status: 403 })

        const logic = availableSourcesLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ availableSourcesForbidden: true })

        jest.spyOn(api.externalDataSources, 'wizard').mockResolvedValueOnce({} as any)
        logic.actions.load()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ availableSourcesForbidden: false })
        logic.unmount()
    })

    it('offers no sources and does not call the absent API on an instance that runs none', async () => {
        preflightLogic.mount()
        preflightLogic.actions.loadPreflightSuccess({ warehouse_sources_enabled: false } as any)
        const wizard = jest.spyOn(api.externalDataSources, 'wizard').mockRejectedValue({ status: 404 })

        const logic = availableSourcesLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ availableSources: {} })
        expect(wizard).not.toHaveBeenCalled()
        logic.unmount()
    })
})
