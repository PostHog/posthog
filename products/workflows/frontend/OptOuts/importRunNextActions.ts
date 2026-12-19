import { urls } from 'scenes/urls'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'
import type { ProviderImportRunApi } from 'products/messaging/frontend/generated/api.schemas'

import type { ImportedDomainSender } from './importedDomainRecords'

// pinned: each key is part of a data-attr and of the "workflows import next action clicked" event
export type ImportNextActionKey = 'verify-domain' | 'add-domain' | 'templates' | 'workflows' | 'contacts' | 'opt-outs'

export interface ImportNextAction {
    key: ImportNextActionKey
    label: string
    to: string
}

const TEMPLATE_PATH = /^\/workflows\/library\/templates\/[^/]+$/
const WORKFLOW_PATH = /^\/workflows\/[^/]+\/workflow$/
const COHORT_PATH = /^\/cohorts\/\d+$/
const OPT_OUTS_PATH = '/workflows/opt-outs'

interface DomainInputs {
    domainSenders: ImportedDomainSender[]
    domainStatuses: Record<number, EmailDomainStatusApi> | null
    domainStatusesLoading: boolean
    /** `null` while the project's senders are still loading. */
    hasVerifiedSender: boolean | null
}

function domainAction({
    domainSenders,
    domainStatuses,
    domainStatusesLoading,
    hasVerifiedSender,
}: DomainInputs): ImportNextAction | null {
    // Until the statuses load, a verified domain can't be told from one that still needs work. A domain whose status
    // read failed, such as one deleted since the import, gets no action.
    const statusesPending =
        domainSenders.some(({ integrationId }) => !domainStatuses?.[integrationId]) &&
        (domainStatuses === null || domainStatusesLoading)
    if (statusesPending) {
        return null
    }
    const unverifiedSenders = domainSenders.filter(
        ({ integrationId }) => domainStatuses?.[integrationId] && !domainStatuses[integrationId].verified
    )
    if (unverifiedSenders.length === 1) {
        return {
            key: 'verify-domain',
            label: `Verify ${unverifiedSenders[0].domain}`,
            to: urls.workflowsEmailDomain(unverifiedSenders[0].integrationId),
        }
    }
    if (unverifiedSenders.length > 1) {
        return { key: 'verify-domain', label: 'Verify sending domains', to: urls.workflows('channels') }
    }
    return hasVerifiedSender === false
        ? { key: 'add-domain', label: 'Set up a sending domain', to: urls.workflows('channels') }
        : null
}

/** What to do after an import, read from the links each step gives the things it imported. */
export function importNextActions({
    run,
    ...domainInputs
}: { run: ProviderImportRunApi } & DomainInputs): ImportNextAction[] {
    const urlsOfImportedItems = run.steps.flatMap((step) =>
        step.items
            .filter((item) => item.url && (item.status === 'created' || item.status === 'skipped'))
            .map((item) => item.url as string)
    )
    const templateUrls = [...new Set(urlsOfImportedItems.filter((url) => TEMPLATE_PATH.test(url)))]
    const cohortUrl = urlsOfImportedItems.find((url) => COHORT_PATH.test(url))
    const domain = domainAction(domainInputs)
    const actions: ImportNextAction[] = domain ? [domain] : []
    if (templateUrls.length === 1) {
        actions.push({ key: 'templates', label: 'Review imported template', to: templateUrls[0] })
    } else if (templateUrls.length > 1) {
        actions.push({ key: 'templates', label: 'Review imported templates', to: urls.workflows('library') })
    }
    if (urlsOfImportedItems.some((url) => WORKFLOW_PATH.test(url))) {
        actions.push({ key: 'workflows', label: 'Open imported workflows', to: urls.workflows() })
    }
    if (cohortUrl) {
        actions.push({ key: 'contacts', label: 'View imported contacts', to: cohortUrl })
    }
    if (urlsOfImportedItems.includes(OPT_OUTS_PATH)) {
        actions.push({ key: 'opt-outs', label: 'Review opt-outs', to: urls.workflows('opt-outs') })
    }
    return actions
}
