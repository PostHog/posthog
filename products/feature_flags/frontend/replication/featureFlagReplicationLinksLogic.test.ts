import { expectLogic } from 'kea-test-utils'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { featureFlagReplicationLinksLogic } from './featureFlagReplicationLinksLogic'

describe('featureFlagReplicationLinksLogic', () => {
    afterEach(resumeKeaLoadersErrors)

    it('reports a failed load and clears it when a retry succeeds', async () => {
        let fail = true
        useMocks({
            get: {
                '/api/projects/:team_id/feature_flag_replication_links/': () => (fail ? [500, {}] : [200, []]),
            },
        })
        initKeaTests()
        silenceKeaLoadersErrors()
        const logic = featureFlagReplicationLinksLogic()
        logic.mount()

        await expectLogic(logic).toFinishAllListeners().toMatchValues({ links: null, linksLoadFailed: true })

        fail = false
        logic.actions.loadLinks()

        await expectLogic(logic).toFinishAllListeners().toMatchValues({ links: [], linksLoadFailed: false })
    })
})
