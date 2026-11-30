import posthog from 'posthog-js'

import { urls } from 'scenes/urls'

import { adventHasWorkflows } from './adventHasWorkflows'

const PINNED_CTA_CLICKED_EVENT = 'workflows advent cta clicked'

export const ADVENT_CTA_PINNED_VARIANTS = {
    control: { label: 'Discover workflows', to: () => urls.workflows() },
    create: { label: 'Create workflow', to: () => urls.workflowNew() },
    emails: { label: 'Send emails with PostHog', to: () => urls.transactional() },
} as const

export type AdventCtaVariant = keyof typeof ADVENT_CTA_PINNED_VARIANTS

export interface AdventCtaVisitor {
    flagValue: unknown
    flagAnswered: boolean
    createsWorkflows: boolean
    sendsEmails: boolean
}

function isVariant(value: unknown): value is AdventCtaVariant {
    return typeof value === 'string' && Object.hasOwn(ADVENT_CTA_PINNED_VARIANTS, value)
}

export function adventCtaEnrolledVariant({
    flagValue,
    flagAnswered,
    createsWorkflows,
    sendsEmails,
}: AdventCtaVisitor): AdventCtaVariant | null {
    const opensEveryVariant = createsWorkflows && sendsEmails
    return flagAnswered && opensEveryVariant && isVariant(flagValue) ? flagValue : null
}

export function reportAdventCtaClicked(variant: AdventCtaVariant): void {
    posthog.capture(PINNED_CTA_CLICKED_EVENT, { variant, has_workflows: adventHasWorkflows() })
}
