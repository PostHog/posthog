import { useActions, useMountedLogic, useValues } from 'kea'
import { useState } from 'react'

import { IconUpload, IconWarning } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonModal, LemonSelect, Link, Spinner } from '@posthog/lemon-ui'

import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { Scene } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { DataTable } from '~/queries/nodes/DataTable/DataTable'
import { ActorsQuery, DataTableNode, NodeKind, ProductKey } from '~/queries/schema/schema-general'
import { AnyPersonScopeFilter, PropertyFilterType } from '~/types'

import { AiEmailDraftStatus } from '../../MessageAudience/AiEmailDraftStatus'
import {
    TRANSACTIONAL_WITHOUT_CATEGORY,
    chosenEmailCategory,
    emailCategoryOptions,
    emailCategoryValue,
} from '../../OptOuts/messageCategoryOptions'
import { optOutCategoriesLogic } from '../../OptOuts/optOutCategoriesLogic'
import { WORKFLOW_OPERATOR_ALLOWLIST } from '../../Workflows/hogflows/filters/HogFlowFilters'
import { RealtimeCohortAudienceNotice } from '../../Workflows/hogflows/steps/components/RealtimeCohortAudienceNotice'
import { SkippedTestAccountFiltersNotice } from '../../Workflows/hogflows/steps/components/SkippedTestAccountFiltersNotice'
import { BroadcastAudienceCohorts } from '../audience/BroadcastAudienceCohorts'
import { broadcastAudienceCohortsLogic } from '../audience/broadcastAudienceCohortsLogic'
import { broadcastAudienceListLogic } from '../audience/broadcastAudienceListLogic'
import { BroadcastAudienceListModal } from '../audience/BroadcastAudienceListModal'
import { broadcastWizardLogic, rateLimitedReachSentence, readFilterTestAccounts } from '../broadcastWizardLogic'
import { BroadcastChannelPicker } from './BroadcastChannelPicker'
import { BroadcastRateLimitSuggestion } from './BroadcastRateLimitSuggestion'

function AudienceSizeErrorDetails({ reason }: { reason: string | null }): JSX.Element | null {
    if (!reason) {
        return null
    }
    return <div className="mt-1 text-muted">Details: {reason}</div>
}

function AudienceSizePreview(): JSX.Element | null {
    const {
        blastRadius,
        blastRadiusLoading,
        blastRadiusError,
        channel,
        channelReach,
        emailRateLimit,
        rateLimitNeeded,
        rateLimitedSendDuration,
        audienceLimit,
    } = useValues(broadcastWizardLogic)

    if (blastRadiusLoading) {
        return <Spinner className="mt-1" />
    }

    if (!blastRadius) {
        return (
            <div className="text-warning text-xs flex items-start gap-1 mt-1">
                <IconWarning className="text-base shrink-0" />
                <div>
                    <div>Couldn't estimate the audience size. Check your filters and try again.</div>
                    <AudienceSizeErrorDetails reason={blastRadiusError} />
                </div>
            </div>
        )
    }

    const { affected, total, limit } = blastRadius
    const exceeded = audienceLimit != null && affected > audienceLimit

    return (
        <div className="text-muted">
            <span className={exceeded && !rateLimitNeeded ? 'text-danger font-semibold' : undefined}>
                approximately {humanFriendlyNumber(affected)} of {humanFriendlyNumber(total)} people.
            </span>
            {channelReach?.channel === channel ? (
                <div className="text-xs" data-attr="broadcast-audience-channel-reach">
                    {humanFriendlyNumber(channelReach.reachable)} of {humanFriendlyNumber(channelReach.total)}{' '}
                    {channelReach.total === 1 ? 'person' : 'people'}{' '}
                    {channel === 'push'
                        ? 'can receive push'
                        : `${channelReach.total === 1 ? 'has' : 'have'} an email address`}
                    .
                </div>
            ) : channel === 'push' ? (
                <div className="text-xs" data-attr="broadcast-audience-push-reach">
                    Only people with push turned on in your app get the notification.
                </div>
            ) : null}
            {rateLimitNeeded ? (
                <BroadcastRateLimitSuggestion />
            ) : exceeded ? (
                <div className="text-danger text-xs" data-attr="broadcast-audience-over-limit">
                    This project can send a broadcast to up to {humanFriendlyNumber(limit)} people right now.
                    {channel === 'email'
                        ? " The project's workflows share one daily email allowance, so a larger broadcast would hold the others up for days." +
                          rateLimitedReachSentence(blastRadius.rate_limited) +
                          ' The limit rises as the project keeps sending with low bounce and spam complaint rates.'
                        : ''}{' '}
                    Add filters to narrow the audience, or{' '}
                    <Link
                        to={urls.workflows('reputation')}
                        target="_blank"
                        data-attr="broadcast-audience-limit-see-sending-limits"
                    >
                        see your sending limits
                    </Link>
                    .
                </div>
            ) : channel === 'email' && emailRateLimit && rateLimitedSendDuration ? (
                <div className="text-xs" data-attr="broadcast-audience-rate-limited-duration">
                    Sends at most {humanFriendlyNumber(emailRateLimit.count)} emails per {emailRateLimit.period}, so
                    about {rateLimitedSendDuration} to reach everyone.
                </div>
            ) : null}
        </div>
    )
}

function MessageCategoryPicker(): JSX.Element {
    const { emailSettings, channel } = useValues(broadcastWizardLogic)
    const { setEmailSettings } = useActions(broadcastWizardLogic)
    const { categories, categoriesLoading } = useValues(optOutCategoriesLogic())
    const selected = categories.find((category) => category.id === emailSettings.messageCategoryId)
    const value =
        channel === 'push'
            ? emailSettings.messageCategoryId
            : emailCategoryValue(emailSettings.messageCategoryId, emailSettings.messageCategoryType)

    return (
        <div className="flex flex-col gap-1 mt-4">
            <span className="font-semibold">Message category</span>
            <span className="text-secondary text-sm">
                People who unsubscribed from this category don't get the {channel === 'push' ? 'notification' : 'email'}
                .{' '}
                <Link to={urls.workflows('opt-outs')} target="_blank">
                    Manage categories
                </Link>
            </span>
            <LemonSelect
                className="max-w-100"
                value={value}
                loading={categoriesLoading}
                onChange={(id) => {
                    const { categoryId, categoryType } = chosenEmailCategory(categories, id)
                    setEmailSettings({ messageCategoryId: categoryId, messageCategoryType: categoryType })
                }}
                options={
                    channel === 'push'
                        ? [
                              { value: null, label: 'No category' },
                              ...categories.map((category) => ({
                                  value: category.id,
                                  label: category.name,
                                  labelInMenu: `${category.name} (${category.category_type})`,
                              })),
                          ]
                        : emailCategoryOptions(categories, value)
                }
                data-attr="broadcast-message-category"
            />
            {(selected?.category_type === 'transactional' || value === TRANSACTIONAL_WITHOUT_CATEGORY) &&
                (channel === 'push' ? (
                    <span className="text-xs text-warning">
                        Transactional notifications go to everyone in the audience, including people who unsubscribed.
                    </span>
                ) : (
                    <span className="text-xs text-danger">
                        Broadcasts send marketing email. Choose a marketing category to save this broadcast.
                    </span>
                ))}
        </div>
    )
}

function AudienceListTable(): JSX.Element {
    const { audienceProperties, broadcast } = useValues(broadcastWizardLogic)
    const [query, setQuery] = useState<DataTableNode>(() => ({
        kind: NodeKind.DataTableNode,
        source: {
            kind: NodeKind.ActorsQuery,
            tags: { productKey: ProductKey.WORKFLOWS, scene: Scene.Broadcast },
            select: ['person_display_name -- Person', 'properties.email -- Email', 'created_at'],
            properties: audienceProperties as AnyPersonScopeFilter[],
            filterTestAccounts: readFilterTestAccounts(broadcast),
            orderBy: ['created_at DESC'],
        } as ActorsQuery,
        full: false,
        showSearch: true,
    }))

    return <DataTable query={query} setQuery={setQuery} uniqueKey="broadcast-audience-list" readOnly />
}

function AudienceListModal({ isOpen, onClose }: { isOpen: boolean; onClose: () => void }): JSX.Element {
    return (
        <LemonModal
            isOpen={isOpen}
            onClose={onClose}
            title="People who match now"
            description="The list updates at send time. People who share an email address get one email."
            width={900}
        >
            {/* Mounted per open, so the list always reflects the current conditions. */}
            {isOpen && <AudienceListTable />}
        </LemonModal>
    )
}

export function BroadcastRecipientsStep(): JSX.Element {
    const cohortConditionsEnabled = useFeatureFlag('WORKFLOWS_COHORT_CONDITIONS')
    const { audienceProperties, linkAudienceRejected, blastRadius, channel, aiEmailDraftLoading } =
        useValues(broadcastWizardLogic)
    // A realtime cohort has to be the audience's only condition.
    const realtimeCohortAlone = !!blastRadius?.realtime_cohort || !!blastRadius?.realtime_cohort_with_other_conditions
    const { setAudienceProperties, sendToEveryoneAfterRejectedLink, stayOnRecipients } =
        useActions(broadcastWizardLogic)
    const { props } = useMountedLogic(broadcastWizardLogic)
    const { openListModal } = useActions(broadcastAudienceListLogic(props))
    const { editableAudience } = useValues(broadcastAudienceCohortsLogic(props))
    const [audienceListOpen, setAudienceListOpen] = useState(false)

    return (
        <div className="flex flex-col gap-2 @container">
            <BroadcastChannelPicker />
            {aiEmailDraftLoading ? <AiEmailDraftStatus status="loading" /> : null}
            <div>
                <h2 className="m-0 text-xl font-semibold">
                    Who should receive this {channel === 'push' ? 'notification' : 'email'}?
                </h2>
                <p className="m-0 text-secondary">
                    Filter by person properties or cohorts, or upload a list. Without filters, the broadcast goes to
                    everyone.
                </p>
            </div>
            {linkAudienceRejected && audienceProperties.length === 0 && (
                <LemonBanner
                    type="warning"
                    action={{
                        children: 'Send to everyone',
                        onClick: sendToEveryoneAfterRejectedLink,
                        'data-attr': 'broadcast-rejected-link-send-to-everyone',
                    }}
                >
                    The link you followed had recipients we couldn't read, so none were added. Add a condition below, or
                    send to everyone.
                </LemonBanner>
            )}
            <div className="flex items-start justify-between gap-2">
                <div>
                    <span className="font-semibold">This broadcast will reach</span> <AudienceSizePreview />
                </div>
                <LemonButton
                    size="small"
                    type="secondary"
                    onClick={() => setAudienceListOpen(true)}
                    data-attr="broadcast-audience-view-list"
                >
                    View list
                </LemonButton>
            </div>
            <AudienceListModal isOpen={audienceListOpen} onClose={() => setAudienceListOpen(false)} />
            <PropertyFilters
                pageKey="broadcast-wizard-recipients"
                propertyFilters={editableAudience}
                addText="Add condition"
                allowNew={!realtimeCohortAlone}
                orFiltering
                sendAllKeyUpdates
                allowRelativeDateOptions
                hideBehavioralCohorts={!cohortConditionsEnabled}
                logicalRowDivider
                onChange={(properties) => {
                    stayOnRecipients()
                    setAudienceProperties(properties)
                }}
                taxonomicGroupTypes={[
                    TaxonomicFilterGroupType.PersonProperties,
                    TaxonomicFilterGroupType.Cohorts,
                    TaxonomicFilterGroupType.Metadata,
                ]}
                taxonomicFilterOptionsFromProp={{
                    [TaxonomicFilterGroupType.Metadata]: [
                        { name: 'distinct_id', propertyFilterType: PropertyFilterType.Person },
                    ],
                }}
                hasRowOperator={false}
                operatorAllowlist={WORKFLOW_OPERATOR_ALLOWLIST}
            />
            <RealtimeCohortAudienceNotice blastRadius={blastRadius} />
            <SkippedTestAccountFiltersNotice blastRadius={blastRadius} />
            {!realtimeCohortAlone && (
                <div>
                    <LemonButton
                        type="secondary"
                        size="small"
                        icon={<IconUpload />}
                        onClick={() => {
                            stayOnRecipients()
                            openListModal()
                        }}
                        data-attr="broadcast-audience-add-list"
                    >
                        Upload a list
                    </LemonButton>
                </div>
            )}
            <BroadcastAudienceCohorts />
            <BroadcastAudienceListModal />
            <MessageCategoryPicker />
        </div>
    )
}
