import {
    PENDING_OAUTH_CONNECTION_FIXTURE,
    setPendingOAuthConnectionCookie,
} from 'scenes/authentication/shared/pendingOAuthConnection.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import { HttpResponse } from 'msw'
import posthog, { PostHog } from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import type { MockSignature } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'

import { type SubmitRecovery, confirmOrganizationLogic } from './confirmOrganizationLogic'

const AI_REFERRING_DOMAIN = 'chatgpt.com'

const ORGANIZATION_NAME_ERROR =
    "Please enter an organization name. You can use your own name if you don't belong to one."

describe('confirmOrganizationLogic', () => {
    let logic: ReturnType<typeof confirmOrganizationLogic.build>

    beforeEach(() => {
        initKeaTests()
        logic = confirmOrganizationLogic()
        logic.mount()
    })

    describe('query params', () => {
        it.each([
            ['Spike', 'Spikes Inc'],
            ['3130', '2600'],
        ])('prefills the form from the URL with the name %p', async (firstName, organizationName) => {
            // A raw URL, not a params object: kea-router passes object values through untouched, so
            // only a real query string parses a name of only digits into a number, which used to crash
            router.actions.push(
                `/organization/confirm-creation?email=spike@spike.com&first_name=${encodeURIComponent(firstName)}&organization_name=${encodeURIComponent(organizationName)}`
            )

            await expectLogic(logic)
                .toDispatchActions(['setEmail', 'setConfirmOrganizationValues'])
                .toMatchValues({
                    confirmOrganization: expect.objectContaining({
                        first_name: firstName,
                        organization_name: organizationName,
                    }),
                    email: 'spike@spike.com',
                })

            expect(logic.values.confirmOrganizationValidationErrors.first_name).toBeUndefined()
            expect(logic.values.confirmOrganizationValidationErrors.organization_name).toBeUndefined()
        })

        it('keeps user input when a later location change re-fires the handler', async () => {
            router.actions.push('/organization/confirm-creation', { email: 'spike@spike.com' })

            logic.actions.setConfirmOrganizationValue('organization_name', 'Spikes Inc')

            // The docs side panel and similar links change the URL without the prefill params.
            router.actions.push('/organization/confirm-creation', { panel: 'docs' })

            await expectLogic(logic).toMatchValues({
                confirmOrganization: expect.objectContaining({ organization_name: 'Spikes Inc' }),
            })
        })
    })

    describe('form', () => {
        describe('signup continuation', () => {
            const originalLocation = window.location

            beforeEach(() => {
                Object.defineProperty(window, 'location', {
                    configurable: true,
                    value: {
                        ...originalLocation,
                        search: '?next=%2Finsights',
                        href: `${originalLocation.origin}/organization/confirm-creation`,
                    },
                })
            })

            afterEach(() => {
                Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
                posthog.persistence = undefined
            })

            it('sends the first-visit referrer posthog-js stored', async () => {
                const captured: { body: Record<string, any> | null } = { body: null }
                useMocks({
                    post: {
                        '/api/social_signup/': async (info) => {
                            captured.body = (await info.request.clone().json()) as Record<string, any>
                            return [201, {}]
                        },
                    },
                })
                posthog.persistence = {
                    get_initial_props: () => ({ $initial_referring_domain: AI_REFERRING_DOMAIN }),
                } as unknown as PostHog['persistence']
                logic.actions.setConfirmOrganizationValues({
                    first_name: 'Example',
                    organization_name: 'Example organization',
                    role_at_organization: 'engineering',
                })

                await expectLogic(logic, () => logic.actions.submitConfirmOrganization()).toDispatchActions([
                    'submitConfirmOrganizationSuccess',
                ])

                expect(captured.body).toMatchObject({ initial_referring_domain: AI_REFERRING_DOMAIN })
            })

            it.each([
                ['/complete/oidc/', '/complete/oidc/'],
                [undefined, '/insights'],
                ['https://example.net/complete/oidc/', '/insights'],
            ])('follows the safe continuation %p before the next destination', async (continueUrl, expected) => {
                useMocks({ post: { '/api/social_signup/': () => [201, { continue_url: continueUrl }] } })
                logic.actions.setConfirmOrganizationValues({
                    first_name: 'Example',
                    organization_name: 'Example organization',
                    role_at_organization: 'engineering',
                })
                await expectLogic(logic, () => logic.actions.submitConfirmOrganization()).toDispatchActions([
                    'submitConfirmOrganizationSuccess',
                ])
                expect(window.location.href).toEqual(expected)
            })
        })

        it('requires a name, an organization name and a role', async () => {
            await expectLogic(logic, () => {
                logic.actions.submitConfirmOrganization()
            }).toMatchValues({
                confirmOrganizationValidationErrors: {
                    first_name: 'Please enter your name',
                    organization_name: ORGANIZATION_NAME_ERROR,
                    role_at_organization: 'Please select your role to continue',
                },
            })
        })

        it.each([
            ['   ', ORGANIZATION_NAME_ERROR],
            ['  Spikes Inc  ', undefined],
        ])('validates the organization name %p on its trimmed value', (organizationName, expectedError) => {
            logic.actions.setConfirmOrganizationValue('organization_name', organizationName)

            expect(logic.values.confirmOrganizationValidationErrors.organization_name).toEqual(expectedError)
        })

        it('shows the organization name error on touch, before any submit', () => {
            expect(logic.values.confirmOrganizationErrors).toEqual({})

            logic.actions.touchConfirmOrganizationField('organization_name')
            expect(logic.values.confirmOrganizationErrors).toEqual({ organization_name: ORGANIZATION_NAME_ERROR })

            logic.actions.setConfirmOrganizationValue('organization_name', 'Spikes Inc')
            expect(logic.values.confirmOrganizationErrors).toEqual({})
        })

        it('puts an API error on the field it names, and lets the next attempt through', async () => {
            useMocks({
                post: {
                    '/api/social_signup/': () => [
                        400,
                        {
                            type: 'validation_error',
                            code: 'invalid_input',
                            detail: 'This name is not allowed.',
                            attr: 'organization_name',
                        },
                    ],
                },
            })
            logic.actions.setConfirmOrganizationValues({
                first_name: 'Spike',
                organization_name: 'Spikes Inc',
                role_at_organization: 'engineering',
            })

            await expectLogic(logic, () => {
                logic.actions.submitConfirmOrganization()
            }).toFinishAllListeners()

            expect(logic.values.confirmOrganizationErrors).toEqual({ organization_name: 'This name is not allowed.' })

            // A manual error only clears when its own field is touched, so without preSubmit clearing
            // it the person could never retry
            await expectLogic(logic, () => {
                logic.actions.submitConfirmOrganization()
            }).toDispatchActions(['submitConfirmOrganizationRequest'])
        })

        it.each<[string, MockSignature, string, SubmitRecovery | null]>([
            ['a gateway timeout', () => [504], 'google-oauth2', { reason: 'timed_out', provider: 'google-oauth2' }],
            ['no answer at all', () => HttpResponse.error(), 'github', { reason: 'timed_out', provider: 'github' }],
            [
                'an expired login session',
                () => [
                    400,
                    {
                        type: 'validation_error',
                        code: 'social_session_expired',
                        detail: 'Your login session expired. Log in again to continue.',
                        attr: null,
                    },
                ],
                'google-oauth2',
                { reason: 'session_expired', provider: 'google-oauth2' },
            ],
            [
                'a timeout with an unknown backend',
                () => [504],
                'not-a-provider',
                { reason: 'timed_out', provider: null },
            ],
            [
                'a field error',
                () => [
                    400,
                    {
                        type: 'validation_error',
                        code: 'invalid_input',
                        detail: 'This name is not allowed.',
                        attr: 'organization_name',
                    },
                ],
                'google-oauth2',
                null,
            ],
        ])(
            'after %s, offers a fresh login only when retrying the form cannot work',
            async (_, response, backend, recovery) => {
                useMocks({ post: { '/api/social_signup/': response } })
                router.actions.push('/organization/confirm-creation', { email: 'spike@example.com', backend })
                logic.actions.setConfirmOrganizationValues({
                    first_name: 'Spike',
                    organization_name: 'Spikes Inc',
                    role_at_organization: 'engineering',
                })

                await expectLogic(logic, () => logic.actions.submitConfirmOrganization()).toFinishAllListeners()

                expect(logic.values.submitRecovery).toEqual(recovery)
                expect(logic.values.confirmOrganizationManualErrors).toEqual(
                    recovery ? {} : { organization_name: 'This name is not allowed.' }
                )
            }
        )
    })

    describe('short step for a signup with a pending OAuth connection', () => {
        const SHORT_STEP_FLAG = FEATURE_FLAGS.OAUTH_SIGNUP_SHORT_ORG_STEP
        const originalLocation = window.location

        function remount({
            variant,
            pendingConnection,
            flagsLoaded = true,
        }: {
            variant: string
            pendingConnection: boolean
            flagsLoaded?: boolean
        }): void {
            logic.unmount()
            setPendingOAuthConnectionCookie(pendingConnection ? PENDING_OAUTH_CONNECTION_FIXTURE : null)
            featureFlagLogic.mount()
            if (flagsLoaded) {
                featureFlagLogic.actions.setFeatureFlags([], { [SHORT_STEP_FLAG]: variant })
            }
            jest.mocked(posthog.capture).mockClear()
            jest.mocked(posthog.captureException).mockClear()
            logic.mount()
            if (!flagsLoaded) {
                featureFlagLogic.actions.setFeatureFlags([], { [SHORT_STEP_FLAG]: variant })
            }
        }

        function captured(eventPrefix: string): [string, Record<string, any>, Record<string, any> | undefined][] {
            return jest
                .mocked(posthog.capture)
                .mock.calls.filter(([event]) => event.startsWith(eventPrefix))
                .map(([event, properties, options]) => [event, properties as Record<string, any>, options])
        }

        beforeEach(() => {
            Object.defineProperty(window, 'location', {
                configurable: true,
                value: {
                    ...originalLocation,
                    search: '',
                    href: `${originalLocation.origin}/organization/confirm-creation`,
                },
            })
        })

        afterEach(() => {
            Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
            setPendingOAuthConnectionCookie(null)
        })

        it.each([
            { variant: 'test', pendingConnection: true, flagsLoaded: true, shortStep: true },
            { variant: 'control', pendingConnection: true, flagsLoaded: true, shortStep: false },
            { variant: 'test', pendingConnection: false, flagsLoaded: true, shortStep: false },
            { variant: 'test', pendingConnection: true, flagsLoaded: false, shortStep: false },
        ])(
            'asks for an organization name unless short step is $shortStep, for $variant with a pending connection $pendingConnection and flags loaded at mount $flagsLoaded',
            ({ variant, pendingConnection, flagsLoaded, shortStep }) => {
                remount({ variant, pendingConnection, flagsLoaded })
                logic.actions.setConfirmOrganizationValues({ first_name: 'Jane Doe', role_at_organization: 'founder' })

                expect(logic.values.isShortStep).toEqual(shortStep)
                expect(logic.values.isConfirmOrganizationValid).toEqual(shortStep)

                logic.actions.setConfirmOrganizationValue('role_at_organization', '')
                expect(logic.values.confirmOrganizationValidationErrors.role_at_organization).toEqual(
                    'Please select your role to continue'
                )
            }
        )

        it.each([
            { variant: 'test', sentOrganizationName: undefined },
            { variant: 'control', sentOrganizationName: 'Name From A Link' },
        ])(
            'sends a name the URL prefilled only from a visible field, in the $variant arm',
            async ({ variant, sentOrganizationName }) => {
                const request: { body: Record<string, any> | null } = { body: null }
                useMocks({
                    post: {
                        '/api/social_signup/': async (info) => {
                            request.body = (await info.request.clone().json()) as Record<string, any>
                            return [201, {}]
                        },
                    },
                })
                remount({ variant, pendingConnection: true })
                router.actions.push(
                    '/organization/confirm-creation?first_name=Jane%20Doe&organization_name=Name%20From%20A%20Link'
                )
                logic.actions.setConfirmOrganizationValue('role_at_organization', 'founder')

                await expectLogic(logic, () => logic.actions.submitConfirmOrganization()).toDispatchActions([
                    'submitConfirmOrganizationSuccess',
                ])

                expect(request.body).toMatchObject({ first_name: 'Jane Doe', role_at_organization: 'founder' })
                expect(request.body?.organization_name).toEqual(sentOrganizationName)
            }
        )

        it('reports the step, every submit, each invalid field, a rejected request and the success', async () => {
            let apiRejectsOrganizationName = true
            useMocks({
                post: {
                    '/api/social_signup/': () =>
                        apiRejectsOrganizationName
                            ? [
                                  400,
                                  {
                                      type: 'validation_error',
                                      code: 'invalid_input',
                                      detail: 'This name is not allowed.',
                                      attr: 'organization_name',
                                  },
                              ]
                            : [201, {}],
                },
            })
            remount({ variant: 'control', pendingConnection: true })

            await expectLogic(logic, () => logic.actions.submitConfirmOrganization()).toFinishAllListeners()
            logic.actions.setConfirmOrganizationValues({
                first_name: 'Jane Doe',
                organization_name: 'Hogflix',
                role_at_organization: 'engineering',
            })
            await expectLogic(logic, () => logic.actions.submitConfirmOrganization()).toFinishAllListeners()
            apiRejectsOrganizationName = false
            await expectLogic(logic, () => logic.actions.submitConfirmOrganization()).toDispatchActions([
                'submitConfirmOrganizationSuccess',
            ])

            const step = { short_step: false, oauth_client_name: 'Claude' }
            const submitted = ['auth create organization submitted', expect.objectContaining(step), undefined]
            const invalid = (field: string): unknown[] => [
                'auth create organization validation failed',
                expect.objectContaining({ field, ...step }),
                undefined,
            ]
            expect(captured('auth ')).toEqual([
                ['auth step viewed', expect.objectContaining({ step: 'create_organization', ...step }), undefined],
                submitted,
                invalid('first_name'),
                invalid('organization_name'),
                invalid('role_at_organization'),
                submitted,
                [
                    'auth create organization failed',
                    expect.objectContaining({
                        status: 400,
                        error_code: 'invalid_input',
                        field: 'organization_name',
                        ...step,
                    }),
                    undefined,
                ],
                submitted,
                [
                    'auth create organization succeeded',
                    expect.objectContaining(step),
                    { transport: 'sendBeacon', send_instantly: true },
                ],
            ])
            expect(posthog.captureException).not.toHaveBeenCalled()
        })

        it('reports a request the server failed as a failure and to error tracking', async () => {
            useMocks({ post: { '/api/social_signup/': () => [504, { detail: 'Gateway timeout' }] } })
            remount({ variant: 'test', pendingConnection: true })
            logic.actions.setConfirmOrganizationValues({ first_name: 'Jane Doe', role_at_organization: 'founder' })

            await expectLogic(logic, () => logic.actions.submitConfirmOrganization()).toFinishAllListeners()

            expect(captured('auth step viewed')).toEqual([
                [
                    'auth step viewed',
                    expect.objectContaining({ step: 'create_organization', short_step: true }),
                    undefined,
                ],
            ])
            expect(captured('auth create organization failed')).toEqual([
                [
                    'auth create organization failed',
                    expect.objectContaining({ status: 504, field: null, short_step: true }),
                    undefined,
                ],
            ])
            expect(posthog.captureException).toHaveBeenCalledTimes(1)
        })
    })
})
