import { closeHub, createHub } from '~/common/utils/db/hub'
import { UUIDT } from '~/common/utils/utils'
import { createTestTeamFixture, insertRow, updateOrganizationAvailableFeatures } from '~/tests/helpers/sql'
import { Hub, Team } from '~/types'

import { HogFunctionInvocationGlobals } from '../../types'
import { HiddenPropertiesManagerService } from './hidden-properties-manager.service'

const EVENT = 1
const PERSON = 2

describe('HiddenPropertiesManagerService', () => {
    let hub: Hub
    let manager: HiddenPropertiesManagerService
    let team: Team
    let organizationId: string

    const addRule = async (name: string, type: number, accessLevel: string): Promise<void> => {
        const propertyDefinitionId = new UUIDT().toString()
        await insertRow(hub.postgres, 'posthog_propertydefinition', {
            id: propertyDefinitionId,
            team_id: team.id,
            project_id: team.project_id,
            name,
            type,
            is_numerical: false,
        })
        await insertRow(hub.postgres, 'access_control_propertyaccesscontrol', {
            id: new UUIDT().toString(),
            team_id: team.id,
            property_definition_id: propertyDefinitionId,
            access_level: accessLevel,
            created_at: new Date().toISOString(),
            updated_at: new Date().toISOString(),
        })
    }

    const globals = (): HogFunctionInvocationGlobals => ({
        project: { id: team.id, name: 'Project', url: '' },
        event: {
            uuid: 'event-uuid',
            event: 'purchase',
            distinct_id: 'distinct-id',
            elements_chain: '',
            timestamp: '2026-01-01T00:00:00Z',
            url: '',
            properties: { secret: 'hidden', granted: 'kept', $set: { email: 'person@example.com' } },
        },
        person: { id: 'person-id', name: 'person@example.com', url: '', properties: { email: 'person@example.com' } },
    })

    beforeEach(async () => {
        hub = await createHub()
        ;({ organizationId, team } = await createTestTeamFixture(hub.postgres))
        manager = new HiddenPropertiesManagerService(hub.postgres, hub.pubSub, hub.teamManager)
        await addRule('secret', EVENT, 'none')
        await addRule('email', PERSON, 'none')
        // A rule that grants access hides nothing.
        await addRule('granted', EVENT, 'read')
    })

    afterEach(async () => {
        await closeHub(hub)
    })

    it.each([
        [
            'removes what the rules hide from a function with an allow list',
            ['property_access_control'],
            { granted: 'kept', $set: {} },
            {},
        ],
        [
            'removes nothing for an organization without property access control',
            [],
            {
                secret: 'hidden',
                granted: 'kept',
                $set: { email: 'person@example.com' },
            },
            { email: 'person@example.com' },
        ],
    ])('%s', async (_name, features, eventProperties, personProperties) => {
        await updateOrganizationAvailableFeatures(
            hub.postgres,
            organizationId,
            features.map((key) => ({ key, name: key }))
        )

        const stripper = await manager.getStripper(team.id)
        const result = stripper.strip(globals(), { allowed_hidden_properties: [] })

        expect(result.event.properties).toEqual(eventProperties)
        expect(result.person!.properties).toEqual(personProperties)
    })
})
