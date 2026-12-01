import { MakeLogicType, actions, afterMount, connect, kea, listeners, path, reducers } from 'kea'
import { forms } from 'kea-forms'
import type { DeepPartial, DeepPartialMap, FieldName, ValidationErrorType } from 'kea-forms'
import { router, urlToAction } from 'kea-router'
import posthog from 'posthog-js'

import api from 'lib/api'
import type { ApiError } from 'lib/api-error'
import { getReferralFollowUp } from 'lib/components/SignupReferralSource'
import { FEATURE_FLAGS, SSO_PROVIDER_NAMES } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic, peekFeatureFlag, reportFeatureFlagExposure } from 'lib/logic/featureFlagLogic'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { getRelativeNextPath } from 'lib/utils/url'
import { captureAuthStepViewed, pendingOAuthConnectionProperties } from 'scenes/authentication/shared/authStepViewed'
import { initialReferrerSignupFields } from 'scenes/authentication/shared/initialReferrer'
import {
    pendingOAuthConnectionLogic,
    readPendingOAuthConnection,
} from 'scenes/authentication/shared/pendingOAuthConnectionLogic'
import type { PendingOAuthConnection } from 'scenes/authentication/shared/pendingOAuthConnectionLogic'

import type { SSOProvider } from '~/types'

export interface ConfirmOrganizationFormValues {
    organization_name?: string
    first_name?: string
    role_at_organization?: string
    referral_source?: string
    referral_source_ai_prompt?: string
    referral_source_influencer?: string
}

const LOGIC_PATH = ['scenes', 'organization', 'confirmOrganizationLogic']
const FORM_KEY = 'confirmOrganization'

// In the order the form renders them, so a failed submit lands on the first field to fix
const FIELDS_IN_RENDER_ORDER: (keyof ConfirmOrganizationFormValues)[] = [
    'first_name',
    'organization_name',
    'role_at_organization',
    'referral_source',
    'referral_source_ai_prompt',
    'referral_source_influencer',
]

// kea-forms ids each field input `<logic path>.<form key>.<field>`
const fieldInputId = (field: keyof ConfirmOrganizationFormValues): string => [...LOGIC_PATH, FORM_KEY, field].join('.')

function renderedFields(isShortStep: boolean): (keyof ConfirmOrganizationFormValues)[] {
    return isShortStep
        ? FIELDS_IN_RENDER_ORDER.filter((field) => field !== 'organization_name')
        : FIELDS_IN_RENDER_ORDER
}

function socialSignupRequest(formValues: ConfirmOrganizationFormValues, isShortStep: boolean): Record<string, unknown> {
    const { organization_name, ...otherValues } = formValues
    // An answer typed into a follow-up that a later referral source edit hid again must not be sent
    const followUp = getReferralFollowUp(formValues.referral_source ?? '')
    return {
        ...otherValues,
        // Trim rather than reject: surrounding whitespace is still a good signup
        first_name: formValues.first_name?.trim(),
        // The short step lets the API name the organization, so a name prefilled from the URL is never sent unseen
        ...(isShortStep ? {} : { organization_name: organization_name?.trim() }),
        referral_source_ai_prompt: followUp === 'ai' ? formValues.referral_source_ai_prompt : '',
        referral_source_influencer: followUp === 'influencer' ? formValues.referral_source_influencer : '',
        ...initialReferrerSignupFields(),
    }
}

// pinned: analytics property names on the create organization events
function createOrganizationProperties(isShortStep: boolean): Record<string, unknown> {
    return { short_step: isShortStep, ...pendingOAuthConnectionProperties() }
}

// No status means the request never got an answer
function isUnexpectedFailure(error: Partial<ApiError>): boolean {
    return error.status === undefined || error.status >= 500
}

function reportCreateOrganizationFailure(error: Partial<ApiError>, isShortStep: boolean): void {
    // pinned: analytics event name and property names
    posthog.capture('auth create organization failed', {
        status: error.status ?? null,
        error_code: error.code ?? null,
        field: error.attr ?? null,
        ...createOrganizationProperties(isShortStep),
    })
    if (isUnexpectedFailure(error)) {
        posthog.captureException(error)
    }
}

// pinned: API error code from SocialSignupSerializer
const SOCIAL_SESSION_EXPIRED_CODE = 'social_session_expired'

export type SubmitRecoveryReason = 'timed_out' | 'session_expired'

export interface SubmitRecovery {
    reason: SubmitRecoveryReason
    provider: SSOProvider | null
}

function submitRecoveryFor(error: Partial<ApiError>, backend: string | null): SubmitRecovery | null {
    const provider = backend && Object.hasOwn(SSO_PROVIDER_NAMES, backend) ? (backend as SSOProvider) : null
    if (error.code === SOCIAL_SESSION_EXPIRED_CODE) {
        return { reason: 'session_expired', provider }
    }
    // The signup can commit after the edge stops waiting, which ends this login session, so retrying the form fails
    if (isUnexpectedFailure(error)) {
        return { reason: 'timed_out', provider }
    }
    return null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface confirmOrganizationLogicValues {
    featureFlags: FeatureFlagsSet // featureFlagLogic
    receivedFeatureFlags: boolean // featureFlagLogic
    pendingConnection: PendingOAuthConnection | null // pendingOAuthConnectionLogic
    confirmOrganization: ConfirmOrganizationFormValues
    confirmOrganizationAllErrors: Record<string, any>
    confirmOrganizationChanged: boolean
    confirmOrganizationErrors: DeepPartialMap<ConfirmOrganizationFormValues, ValidationErrorType>
    confirmOrganizationHasErrors: boolean
    confirmOrganizationManualErrors: Record<string, any>
    confirmOrganizationTouched: boolean
    confirmOrganizationTouches: Record<string, boolean>
    confirmOrganizationValidationErrors: DeepPartialMap<ConfirmOrganizationFormValues, ValidationErrorType>
    email: string
    hasPrefilled: boolean
    isConfirmOrganizationSubmitting: boolean
    isConfirmOrganizationValid: boolean
    isShortStep: boolean
    showConfirmOrganizationErrors: boolean
    showNewOrgWarning: boolean
    submitRecovery: SubmitRecovery | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface confirmOrganizationLogicActions {
    resetConfirmOrganization: (values?: ConfirmOrganizationFormValues) => {
        values?: ConfirmOrganizationFormValues
    }
    setConfirmOrganizationManualErrors: (errors: Record<string, any>) => {
        errors: Record<string, any>
    }
    setConfirmOrganizationValue: (
        key: FieldName,
        value: any
    ) => {
        name: FieldName
        value: any
    }
    setConfirmOrganizationValues: (values: DeepPartial<ConfirmOrganizationFormValues>) => {
        values: DeepPartial<ConfirmOrganizationFormValues>
    }
    setEmail: (email: string) => {
        email: string
    }
    setHasPrefilled: () => {
        value: true
    }
    setShortStep: (isShortStep: boolean) => {
        isShortStep: boolean
    }
    setShowNewOrgWarning: (show: boolean) => {
        show: boolean
    }
    setSubmitRecovery: (submitRecovery: SubmitRecovery | null) => {
        submitRecovery: SubmitRecovery | null
    }
    submitConfirmOrganization: () => {
        value: boolean
    }
    submitConfirmOrganizationFailure: (
        error: Error,
        errors: Record<string, any>
    ) => {
        error: Error
        errors: Record<string, any>
    }
    submitConfirmOrganizationRequest: (confirmOrganization: ConfirmOrganizationFormValues) => {
        confirmOrganization: ConfirmOrganizationFormValues
    }
    submitConfirmOrganizationSuccess: (confirmOrganization: ConfirmOrganizationFormValues) => {
        confirmOrganization: ConfirmOrganizationFormValues
    }
    touchConfirmOrganizationField: (key: string) => {
        key: string
    }
}

export type confirmOrganizationLogicType = MakeLogicType<
    confirmOrganizationLogicValues,
    confirmOrganizationLogicActions
>

export const confirmOrganizationLogic = kea<confirmOrganizationLogicType>([
    path(LOGIC_PATH),
    connect(() => ({
        values: [
            featureFlagLogic,
            ['featureFlags', 'receivedFeatureFlags'],
            pendingOAuthConnectionLogic,
            ['pendingConnection'],
        ],
    })),
    actions({
        setEmail: (email: string) => ({
            email,
        }),
        setHasPrefilled: true,
        setShortStep: (isShortStep: boolean) => ({ isShortStep }),
        setShowNewOrgWarning: (show: boolean) => ({ show }),
        setSubmitRecovery: (submitRecovery: SubmitRecovery | null) => ({ submitRecovery }),
    }),

    reducers({
        submitRecovery: [
            null as SubmitRecovery | null,
            {
                setSubmitRecovery: (_, { submitRecovery }) => submitRecovery,
            },
        ],
        isShortStep: [
            false,
            {
                setShortStep: (_, { isShortStep }) => isShortStep,
            },
        ],
        showNewOrgWarning: [
            false,
            {
                setShowNewOrgWarning: (_, { show }) => show,
            },
        ],
        email: [
            '',
            {
                setEmail: (_, { email }) => email,
            },
        ],
        hasPrefilled: [
            false,
            {
                setHasPrefilled: () => true,
            },
        ],
    }),

    forms(({ actions, values }) => ({
        confirmOrganization: {
            options: {
                showErrorsOnTouch: true,
            },
            defaults: {
                organization_name: '',
                first_name: '',
                role_at_organization: '',
                // The partner that started the OAuth connection is where this person heard about PostHog
                referral_source: readPendingOAuthConnection()?.clientName ?? '',
                referral_source_ai_prompt: '',
                referral_source_influencer: '',
            } as ConfirmOrganizationFormValues,
            // A selector, so the errors follow the arm as well as the form values
            errors: [
                (s) => [s.confirmOrganization, s.isShortStep],
                (
                    { organization_name, first_name, role_at_organization }: ConfirmOrganizationFormValues,
                    isShortStep: boolean
                ) => ({
                    first_name: !first_name?.trim() ? 'Please enter your name' : undefined,
                    organization_name:
                        !isShortStep && !organization_name?.trim()
                            ? "Please enter an organization name. You can use your own name if you don't belong to one."
                            : undefined,
                    role_at_organization: !role_at_organization ? 'Please select your role to continue' : undefined,
                }),
            ],

            // A manual error from a rejected attempt counts as a validation error, and only its own
            // field being touched clears it. Without this, fixing a different field never submits.
            preSubmit: () => {
                actions.setConfirmOrganizationManualErrors({})
            },

            submit: async (formValues) => {
                actions.setSubmitRecovery(null)
                let continueUrl: string | null = null
                try {
                    // nosemgrep: prefer-codegen-api -- Legacy raw API call with a hand-written URL and an unchecked response type. No generated function covers this endpoint yet. Find out why the generated client skips it (no schema, no product tag, or excluded from the spec) and fix that first.
                    const response = await api.create(
                        'api/social_signup/',
                        socialSignupRequest(formValues, values.isShortStep)
                    )
                    continueUrl = typeof response?.continue_url === 'string' ? response.continue_url : null
                } catch (error: any) {
                    reportCreateOrganizationFailure(error, values.isShortStep)
                    const recovery = submitRecoveryFor(
                        error,
                        new URLSearchParams(router.values.location.search).get('backend')
                    )
                    const attr = error.attr as keyof ConfirmOrganizationFormValues | undefined
                    if (recovery) {
                        actions.setSubmitRecovery(recovery)
                    } else if (attr && renderedFields(values.isShortStep).includes(attr) && error.detail) {
                        // Put the message on the field the API names, rather than in a toast that
                        // leaves the person guessing which input to fix
                        actions.setConfirmOrganizationManualErrors({ [attr]: String(error.detail) })
                    } else {
                        console.error('error', error)
                        lemonToast.error(error.detail || 'Failed to create organization')
                    }
                    // Rethrow so kea-forms keeps the errors on screen. A swallowed rejection counts
                    // as a successful submit, which hides them again.
                    throw error
                }

                const nextUrl =
                    getRelativeNextPath(continueUrl, location) ||
                    getRelativeNextPath(new URLSearchParams(location.search).get('next'), location)

                // this url is validated in getRelativeNextPath as either being relative or on the same origin
                // nosemgrep: javascript.browser.security.open-redirect.js-open-redirect
                location.href = nextUrl || '/'
            },
        },
    })),

    listeners(({ values }) => ({
        submitConfirmOrganization: () => {
            // pinned: analytics event name
            posthog.capture('auth create organization submitted', createOrganizationProperties(values.isShortStep))
        },
        submitConfirmOrganizationSuccess: () => {
            // pinned: analytics event name. Sent at once, as the submit already started the navigation away.
            posthog.capture('auth create organization succeeded', createOrganizationProperties(values.isShortStep), {
                transport: 'sendBeacon',
                send_instantly: true,
            })
        },
        // kea-forms passes its own `errors` payload here, but reads it off a selector that does not
        // exist, so it always arrives undefined. Take the errors from the logic instead.
        submitConfirmOrganizationFailure: () => {
            // The submit's own catch reports a request the API rejected, so this reports only the form's checks
            for (const field of renderedFields(values.isShortStep)) {
                if (values.confirmOrganizationValidationErrors[field]) {
                    // pinned: analytics event name
                    posthog.capture('auth create organization validation failed', {
                        field,
                        ...createOrganizationProperties(values.isShortStep),
                    })
                }
            }

            const errors = values.confirmOrganizationAllErrors
            const firstInvalidField = FIELDS_IN_RENDER_ORDER.find((field) => errors[field])
            if (!firstInvalidField) {
                return
            }
            const input = document.getElementById(fieldInputId(firstInvalidField))
            // preventScroll so the smooth scroll below is the only movement the person sees
            input?.focus({ preventScroll: true })
            input?.scrollIntoView({ behavior: 'smooth', block: 'center' })
        },
    })),

    afterMount(({ actions, values }) => {
        // Pick the arm once, so late flags cannot reshape a half-filled form, and expose only eligible people
        if (values.pendingConnection && values.receivedFeatureFlags) {
            reportFeatureFlagExposure(values.featureFlags, FEATURE_FLAGS.OAUTH_SIGNUP_SHORT_ORG_STEP)
            actions.setShortStep(
                peekFeatureFlag(values.featureFlags, FEATURE_FLAGS.OAUTH_SIGNUP_SHORT_ORG_STEP) === 'test'
            )
        }
        captureAuthStepViewed('create_organization', null, { short_step: values.isShortStep })
    }),

    urlToAction(({ actions, values }) => ({
        '/organization/confirm-creation': (_, __, ___, { search }) => {
            // Prefill from the URL once. Later location changes on this same page (for example
            // opening the docs side panel) re-fire this handler with empty params, which would
            // otherwise wipe what the user has typed.
            if (values.hasPrefilled) {
                return
            }
            actions.setHasPrefilled()

            // Read the raw query string, because kea-router parses a value that looks like a number
            // into one. A name of only digits must stay text for the validators to trim it.
            const params = new URLSearchParams(search)
            const email = params.get('email')
            const organizationName = params.get('organization_name')
            const firstName = params.get('first_name')

            if (email) {
                actions.setEmail(email)
            }
            const prefill: DeepPartial<ConfirmOrganizationFormValues> = {}
            if (organizationName) {
                prefill.organization_name = organizationName
            }
            if (firstName) {
                prefill.first_name = firstName
            }
            if (Object.keys(prefill).length > 0) {
                actions.setConfirmOrganizationValues(prefill)
            }
        },
    })),
])
