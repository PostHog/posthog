import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel } from '~/types'

import { accessDetailLogic } from './accessDetailLogic'

describe('accessDetailLogic', () => {
    it.each(['member', 'service_account'] as const)(
        'saves object and property rules for a %s membership',
        async (scopeType) => {
            let objectRules: Record<string, unknown>[] = []
            let propertyRules: Record<string, unknown>[] = []
            useMocks({
                get: {
                    '/api/projects/:id/access_control_member_objects/': ({ request }) => ({
                        results:
                            new URL(request.url).searchParams.get('member_id') === 'membership-1' ? objectRules : [],
                    }),
                    '/api/projects/:id/access_control_member_properties/': ({ request }) => ({
                        results:
                            new URL(request.url).searchParams.get('member_id') === 'membership-1' ? propertyRules : [],
                    }),
                },
                put: {
                    '/api/projects/:id/access_control_object_rules/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, unknown>
                        if (body.organization_member !== 'membership-1') {
                            return [400, { detail: 'Expected a membership-scoped rule' }]
                        }
                        objectRules = [body]
                        return body
                    },
                },
                post: {
                    '/api/projects/:id/property_access_controls/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, unknown>
                        if (body.organization_member !== 'membership-1') {
                            return [400, { detail: 'Expected a membership-scoped rule' }]
                        }
                        propertyRules = [body]
                        return body
                    },
                },
            })
            initKeaTests()
            const logic = accessDetailLogic({ projectId: '997', scopeType, subjectId: 'membership-1' })
            const unmount = logic.mount()
            try {
                await expectLogic(logic).toDispatchActions(['loadObjectsSuccess', 'loadPropertiesSuccess'])
                await expectLogic(logic, () =>
                    logic.actions.setObjectRule('dashboard', '123', AccessControlLevel.Viewer)
                )
                    .toDispatchActions(['loadObjectsSuccess'])
                    .toMatchValues({
                        objects: [
                            {
                                resource: 'dashboard',
                                resource_id: '123',
                                organization_member: 'membership-1',
                                access_level: 'viewer',
                            },
                        ],
                    })
                await expectLogic(logic, () => logic.actions.setPropertyRule('property-1', 'none'))
                    .toDispatchActions(['loadPropertiesSuccess'])
                    .toMatchValues({
                        properties: [
                            {
                                property_definition_id: 'property-1',
                                organization_member: 'membership-1',
                                access_level: 'none',
                            },
                        ],
                    })
            } finally {
                unmount()
            }
        }
    )
})
