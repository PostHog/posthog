import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { LemonBanner, LemonButton, LemonCheckbox, LemonSegmentedButton, Popover } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { RecommendationsConversionSource as ConversionSourceKind } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsLogic'
import { marketingAnalyticsSettingsLogic } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsSettingsLogic'

import { conversionSourceLabel } from './recommendations'
import { recommendationsLogic } from './recommendationsLogic'

const CHECKING_TARGETS = 'Checking your target CPAs…'

export function RecommendationsConversionSource(): JSX.Element | null {
    const { conversion_goals, conversionSource, conversionSourceSaving, responseLoading } =
        useValues(recommendationsLogic)
    const { setConversionSource, openDataGapTarget } = useActions(recommendationsLogic)
    const { marketingAnalyticsConfig, hasAppliedTargetCpa, targetCpaAccountsLoading } = useValues(
        marketingAnalyticsSettingsLogic
    )
    const { loadTargetCpaAccounts } = useActions(marketingAnalyticsSettingsLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })

    const markedIds = conversion_goals
        .filter((goal) => goal.use_in_recommendations)
        .map((goal) => goal.conversion_goal_id)
    const [open, setOpen] = useState(false)
    const [source, setSource] = useState<ConversionSourceKind>('google_ads')
    const [selected, setSelected] = useState<string[]>([])

    if (restrictedReason) {
        return conversionSource ? (
            <span className="text-secondary">{conversionSourceLabel(conversionSource)}</span>
        ) : null
    }

    const markedNames = conversion_goals
        .filter((goal) => goal.use_in_recommendations)
        .map((goal) => goal.conversion_goal_name)
    const nextIds = source === 'posthog' ? selected : []
    const changed = [...nextIds].sort().join(',') !== [...markedIds].sort().join(',')
    const hasTargets = Object.keys(marketingAnalyticsConfig?.target_cpa_by_account ?? {}).length > 0
    const checkingTargets = hasTargets && targetCpaAccountsLoading
    const saveDisabledReason =
        source === 'posthog' && !selected.length
            ? 'Pick at least one conversion goal'
            : !changed
              ? 'No changes to save'
              : checkingTargets
                ? CHECKING_TARGETS
                : null
    const openPicker = (): void => {
        // Only a target that applies today stops applying, so the accounts' current conversions decide the warning.
        if (hasTargets) {
            loadTargetCpaAccounts()
        }
        setSource(markedIds.length ? 'posthog' : 'google_ads')
        setSelected(markedIds)
        setOpen(true)
    }
    const save = (): void => {
        setConversionSource(nextIds)
        setOpen(false)
    }

    return (
        <Popover
            visible={open}
            onClickOutside={() => setOpen(false)}
            placement="bottom-start"
            overlay={
                <div className="flex w-80 flex-col gap-3 p-2">
                    <strong>Judge CPAs by</strong>
                    <LemonSegmentedButton
                        fullWidth
                        size="small"
                        value={source}
                        onChange={setSource}
                        options={[
                            { value: 'google_ads', label: 'Google Ads' },
                            { value: 'posthog', label: 'PostHog' },
                        ]}
                    />
                    {source === 'posthog' &&
                        (conversion_goals.length ? (
                            <div className="flex flex-col gap-1">
                                <span className="text-xs text-secondary">Count these conversion goals</span>
                                {conversion_goals.map((goal) => (
                                    <LemonCheckbox
                                        key={goal.conversion_goal_id}
                                        label={goal.conversion_goal_name}
                                        checked={selected.includes(goal.conversion_goal_id)}
                                        onChange={(checked) =>
                                            setSelected(
                                                checked
                                                    ? [...selected, goal.conversion_goal_id]
                                                    : selected.filter((id) => id !== goal.conversion_goal_id)
                                            )
                                        }
                                    />
                                ))}
                            </div>
                        ) : (
                            <div className="flex flex-col items-start gap-2">
                                <span className="text-xs text-secondary">
                                    No conversion goals yet. Create one to judge CPAs by PostHog conversions.
                                </span>
                                <LemonButton
                                    size="small"
                                    type="secondary"
                                    onClick={() => {
                                        setOpen(false)
                                        openDataGapTarget('edit_conversion_goals', 'modal_conversion_source')
                                    }}
                                    data-attr="marketing-recommendations-conversion-source-create-goal"
                                >
                                    Create a conversion goal
                                </LemonButton>
                            </div>
                        ))}
                    {/* A failed lookup leaves it unknown, so the warning shows rather than risk silently dropping targets. */}
                    {changed && hasTargets && !checkingTargets && hasAppliedTargetCpa !== false && (
                        <LemonBanner type="warning">
                            Your target CPAs count the conversions in use now, so they stop applying until you enter
                            them again in marketing analytics settings.
                        </LemonBanner>
                    )}
                    <div className="flex justify-end gap-2">
                        <LemonButton size="small" onClick={() => setOpen(false)}>
                            Cancel
                        </LemonButton>
                        <LemonButton
                            size="small"
                            type="primary"
                            onClick={save}
                            loading={saveDisabledReason === CHECKING_TARGETS}
                            disabledReason={saveDisabledReason}
                            data-attr="marketing-recommendations-conversion-source-save"
                        >
                            Save
                        </LemonButton>
                    </div>
                </div>
            }
        >
            <LemonButton
                size="xsmall"
                type="tertiary"
                loading={conversionSourceSaving || responseLoading}
                onClick={() => (open ? setOpen(false) : openPicker())}
                data-attr="marketing-recommendations-conversion-source"
            >
                {/* The response says what was counted, which differs from the choice while PostHog conversions fall back. */}
                {conversionSourceLabel(
                    conversionSource ?? { kind: markedNames.length ? 'posthog' : 'google_ads', goalNames: markedNames }
                )}
            </LemonButton>
        </Popover>
    )
}
