import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { CustomerJourneySelect } from './CustomerJourneySelect'
import { customerJourneysLogic } from './customerJourneysLogic'
import { DeleteJourneyButton } from './DeleteJourneyButton'
import { journeyEditorLogic } from './journeyEditorLogic'

export function CustomerJourneysSceneActions(): JSX.Element {
    const { isEditMode, stagedNodes, isSaving } = useValues(journeyEditorLogic)
    const { saveChanges, cancelChanges } = useActions(journeyEditorLogic)
    const { activeJourney } = useValues(customerJourneysLogic)

    const accessControlDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.CustomerAnalytics,
        AccessControlLevel.Editor
    )

    if (isEditMode) {
        return (
            <div className="flex items-center gap-2">
                <span className="text-sm text-muted font-medium whitespace-nowrap">
                    {stagedNodes.length} step{stagedNodes.length !== 1 ? 's' : ''} to add
                </span>
                <LemonButton type="secondary" size="small" onClick={cancelChanges}>
                    Cancel
                </LemonButton>
                <LemonButton
                    type="primary"
                    size="small"
                    onClick={saveChanges}
                    disabledReason={
                        accessControlDisabledReason ?? (stagedNodes.length === 0 ? 'No steps staged' : undefined)
                    }
                    loading={isSaving}
                >
                    Save
                </LemonButton>
            </div>
        )
    }

    return (
        <>
            <CustomerJourneySelect />
            <LemonButton
                type="primary"
                size="small"
                to={urls.customerJourneyTemplates()}
                data-attr="new-journey"
                disabledReason={accessControlDisabledReason}
            >
                New journey
            </LemonButton>
            {activeJourney && (
                <LemonButton
                    type="secondary"
                    size="small"
                    to={`${urls.customerJourneyEdit(activeJourney.id)}?insightId=${activeJourney.insight}`}
                    data-attr="edit-journey"
                >
                    Edit
                </LemonButton>
            )}
            <DeleteJourneyButton />
        </>
    )
}
