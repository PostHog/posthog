import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { LemonButton, LemonInput } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { teamLogic } from 'scenes/teamLogic'

import { marketingAnalyticsSettingsLogic } from '../../logic/marketingAnalyticsSettingsLogic'
import { QuillRecommendationThresholdsSettings } from './QuillRecommendationThresholdsSettings'

const RECOMMENDATION_THRESHOLDS_DESCRIPTION =
    'Set how much data a campaign, search term, or ad group needs before Google Ads recommendations judge it.'

const INVALID_THRESHOLD_MESSAGE = 'Enter a whole number of 1 or more, or leave it empty to use the default.'

export interface RecommendationThresholdField {
    key: string
    label: string
    description: string
    draft: string
    placeholder: string | undefined
    error: string | null
    saveDisabledReason: string | null
    onDraftChange: (draft: string) => void
    onSave: () => void
}

function parseThreshold(draft: string): number | null | undefined {
    const trimmed = draft.trim()
    if (trimmed === '') {
        return null
    }
    const value = Number(trimmed)
    return Number.isInteger(value) && value >= 1 ? value : undefined
}

function useThresholdField({
    key,
    label,
    description,
    saved,
    defaultValue,
    saving,
    restrictedReason,
    save,
}: {
    key: string
    label: string
    description: string
    saved: number | null
    defaultValue: number | undefined
    saving: boolean
    restrictedReason: string | null
    save: (value: number | null) => void
}): RecommendationThresholdField {
    const [draft, setDraft] = useState(saved === null ? '' : String(saved))

    useEffect(() => {
        setDraft(saved === null ? '' : String(saved))
    }, [saved])

    const parsed = parseThreshold(draft)
    const error = parsed === undefined ? INVALID_THRESHOLD_MESSAGE : null

    return {
        key,
        label,
        description:
            defaultValue === undefined
                ? `${description} Leave empty to use the default.`
                : `${description} Leave empty to use the default (${defaultValue}).`,
        draft,
        placeholder: defaultValue === undefined ? undefined : String(defaultValue),
        error,
        saveDisabledReason:
            restrictedReason ??
            (error ? error : parsed === saved ? 'No changes to save' : saving ? 'Saving changes' : null),
        onDraftChange: setDraft,
        onSave: () => {
            if (parsed !== undefined) {
                save(parsed)
            }
        },
    }
}

export function RecommendationThresholdsSettings(): JSX.Element {
    const { marketingAnalyticsConfig } = useValues(marketingAnalyticsSettingsLogic)
    const { updateRecommendationMinCampaignConversions, updateRecommendationMinClicks } = useActions(
        marketingAnalyticsSettingsLogic
    )
    const { currentTeamLoading } = useValues(teamLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })
    const quillSurface = useQuillSurface()
    const defaults = marketingAnalyticsConfig?.recommendation_threshold_defaults

    const fields = [
        useThresholdField({
            key: 'min-campaign-conversions',
            label: 'Minimum conversions per campaign',
            description:
                "Recommendations judge a campaign's cost per conversion only once it has this many conversions in the selected dates.",
            saved: marketingAnalyticsConfig?.recommendation_min_campaign_conversions ?? null,
            defaultValue: defaults?.min_campaign_conversions,
            saving: currentTeamLoading,
            restrictedReason,
            save: updateRecommendationMinCampaignConversions,
        }),
        useThresholdField({
            key: 'min-clicks',
            label: 'Minimum clicks',
            description:
                'Recommendations judge a search term or ad group only once it has this many clicks in the selected dates.',
            saved: marketingAnalyticsConfig?.recommendation_min_clicks ?? null,
            defaultValue: defaults?.min_clicks,
            saving: currentTeamLoading,
            restrictedReason,
            save: updateRecommendationMinClicks,
        }),
    ]

    if (quillSurface) {
        return (
            <QuillRecommendationThresholdsSettings
                currentTeamLoading={currentTeamLoading}
                restrictedReason={restrictedReason}
                description={RECOMMENDATION_THRESHOLDS_DESCRIPTION}
                fields={fields}
            />
        )
    }

    return (
        <div className="space-y-4">
            <div>
                <h3 className="text-lg font-semibold mb-2 flex items-center gap-2">
                    Recommendations
                    {currentTeamLoading && <Spinner className="text-muted" />}
                </h3>
                <p className="text-muted-foreground text-sm mb-4">{RECOMMENDATION_THRESHOLDS_DESCRIPTION}</p>
            </div>

            <div className="space-y-6">
                {fields.map((field) => (
                    <div key={field.key}>
                        <label className="text-sm font-medium mb-2 block" htmlFor={`recommendation-${field.key}`}>
                            {field.label}
                        </label>
                        <div className="max-w-md flex items-center gap-2">
                            <LemonInput
                                id={`recommendation-${field.key}`}
                                type="text"
                                inputMode="numeric"
                                value={field.draft}
                                onChange={field.onDraftChange}
                                onPressEnter={() => !field.saveDisabledReason && field.onSave()}
                                placeholder={field.placeholder}
                                className="w-32"
                                status={field.error ? 'danger' : undefined}
                                data-attr={`recommendation-${field.key}-input`}
                                disabledReason={restrictedReason}
                            />
                            <LemonButton
                                type="primary"
                                size="small"
                                onClick={field.onSave}
                                loading={currentTeamLoading}
                                disabledReason={field.saveDisabledReason}
                                data-attr={`recommendation-${field.key}-save-button`}
                            >
                                Save
                            </LemonButton>
                        </div>
                        <p className={`text-xs mt-1 ${field.error ? 'text-danger' : 'text-muted-foreground'}`}>
                            {field.error ?? field.description}
                        </p>
                    </div>
                ))}
            </div>
        </div>
    )
}
