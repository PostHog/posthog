import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_TEAM, MOCK_TEAM_ID } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { organizationLogic } from 'scenes/organizationLogic'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { FeatureFlagReplicationLinkApi } from 'products/feature_flags/frontend/generated/api.schemas'

import { featureFlagReplicationLinksLogic } from './featureFlagReplicationLinksLogic'

const STAGING = { id: 1, name: 'Staging' }
const PRODUCTION = { id: 2, name: 'Production' }
const EU = { id: 3, name: 'EU' }
const CURRENT = { id: MOCK_TEAM_ID, name: MOCK_DEFAULT_TEAM.name }

function link(
    id: number,
    source: { id: number; name: string },
    target: { id: number; name: string }
): FeatureFlagReplicationLinkApi {
    return { id, source_project: source, target_project: target, created_at: '2026-01-01T00:00:00Z' }
}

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

    it.each<{
        name: string
        links: FeatureFlagReplicationLinkApi[]
        sourceLinkId: number | null
        targetLinkIds: number[]
        targetOptionIds?: number[]
    }>([
        {
            name: 'a project that sends offers the projects it does not send to yet',
            links: [link(10, CURRENT, PRODUCTION)],
            sourceLinkId: null,
            targetLinkIds: [10],
            targetOptionIds: [STAGING.id, EU.id],
        },
        {
            name: 'a project that receives shows where flags come from',
            links: [link(11, STAGING, CURRENT)],
            sourceLinkId: 11,
            targetLinkIds: [],
        },
    ])('$name', async ({ links, sourceLinkId, targetLinkIds, targetOptionIds }) => {
        useMocks({
            get: { '/api/projects/:team_id/feature_flag_replication_links/': () => [200, links] },
        })
        initKeaTests()
        organizationLogic.mount()
        organizationLogic.actions.loadCurrentOrganizationSuccess({
            ...MOCK_DEFAULT_ORGANIZATION,
            teams: [MOCK_DEFAULT_TEAM, ...[STAGING, PRODUCTION, EU].map((team) => ({ ...MOCK_DEFAULT_TEAM, ...team }))],
        })
        const logic = featureFlagReplicationLinksLogic()
        logic.mount()

        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.sourceLink?.id ?? null).toEqual(sourceLinkId)
        expect(logic.values.targetLinks.map((targetLink) => targetLink.id)).toEqual(targetLinkIds)
        if (targetOptionIds) {
            expect(logic.values.targetOptions.map((option) => option.id)).toEqual(targetOptionIds)
        }
    })
})
