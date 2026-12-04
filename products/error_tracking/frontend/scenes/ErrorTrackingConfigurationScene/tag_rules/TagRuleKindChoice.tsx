import { useActions, useValues } from 'kea'

import { LemonSegmentedButton, Link } from '@posthog/lemon-ui'
import { Button, Text, ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { DecisionModelRuleAvailabilityEnumApi, IssueTagRuleKindEnumApi } from '../../../generated/api.schemas'
import { tagRuleModalLogic } from './tagRuleModalLogic'

const LEAD_IN = 'Apply this tag when'
const KIND_LABELS: Record<IssueTagRuleKindEnumApi, string> = {
    [IssueTagRuleKindEnumApi.Property]: 'Properties match',
    [IssueTagRuleKindEnumApi.DecisionModel]: 'Decision model says yes',
}
const AI_NOT_APPROVED = 'AI data processing is not approved for your organization'
const DECISION_MODEL_UNAVAILABLE = 'Decision model rules are not available for this project'
const RULE_IS_OFF = "This rule tags no new issues, and its question can't be changed."
const AI_SETTINGS_LINK = 'organization settings'
const AI_SETTINGS_LINK_DATA_ATTR = 'error-tracking-tag-rule-ai-settings'

export function TagRuleKindChoice(): JSX.Element | null {
    const { rule, showsRuleKind, canUseDecisionModel, isDecisionModelRule, decisionModelRuleAvailability } =
        useValues(tagRuleModalLogic)
    const { updateKind } = useActions(tagRuleModalLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (!showsRuleKind) {
        return null
    }

    const isNew = rule.id === 'new'
    const aiNotApproved =
        decisionModelRuleAvailability === DecisionModelRuleAvailabilityEnumApi.AiDataProcessingNotApproved
    const blockedReason = canUseDecisionModel ? undefined : aiNotApproved ? AI_NOT_APPROVED : DECISION_MODEL_UNAVAILABLE
    // A property rule runs without the decision model, so an edit of one does not show the reason.
    const showsBlockedReason = !!blockedReason && (isNew || isDecisionModelRule)
    const ruleIsOff = !!blockedReason && !isNew && isDecisionModelRule
    const aiSettingsUrl = urls.settings('organization-details', 'organization-ai-consent')
    const options: {
        value: IssueTagRuleKindEnumApi
        label: string
        'data-attr': string
        disabledReason?: string
    }[] = [
        {
            value: IssueTagRuleKindEnumApi.Property,
            label: KIND_LABELS[IssueTagRuleKindEnumApi.Property],
            'data-attr': 'error-tracking-tag-rule-kind-property',
        },
        {
            value: IssueTagRuleKindEnumApi.DecisionModel,
            label: KIND_LABELS[IssueTagRuleKindEnumApi.DecisionModel],
            'data-attr': 'error-tracking-tag-rule-kind-decision-model',
            disabledReason: blockedReason,
        },
    ]
    const blockedNote = showsBlockedReason ? (
        <>
            <span>{`${blockedReason}. `}</span>
            {aiNotApproved && (
                <span>
                    An admin can approve it in{' '}
                    {todayRailNav ? (
                        <Button
                            variant="link"
                            size="inline"
                            nativeButton={false}
                            render={<LinkPrimitive to={aiSettingsUrl} target="_blank" />}
                            data-attr={AI_SETTINGS_LINK_DATA_ATTR}
                        >
                            {AI_SETTINGS_LINK}
                        </Button>
                    ) : (
                        <Link to={aiSettingsUrl} target="_blank" data-attr={AI_SETTINGS_LINK_DATA_ATTR}>
                            {AI_SETTINGS_LINK}
                        </Link>
                    )}
                    .{' '}
                </span>
            )}
            {ruleIsOff && <span>{RULE_IS_OFF}</span>}
        </>
    ) : null

    if (todayRailNav) {
        return (
            <div className="flex flex-col gap-2">
                <div className="flex flex-wrap items-center gap-2">
                    <Text size="sm" variant="muted" render={<span className="m-0" />}>
                        {LEAD_IN}
                    </Text>
                    {isNew ? (
                        <ToggleGroup
                            variant="outline"
                            size="sm"
                            aria-label={LEAD_IN}
                            value={[rule.kind]}
                            onValueChange={(next: string[]) => {
                                const kind = next[0] as IssueTagRuleKindEnumApi | undefined
                                if (kind) {
                                    updateKind(kind)
                                }
                            }}
                        >
                            {options.map((option) => (
                                <ToggleGroupItem
                                    key={option.value}
                                    value={option.value}
                                    disabledReason={option.disabledReason}
                                    data-attr={option['data-attr']}
                                >
                                    {option.label}
                                </ToggleGroupItem>
                            ))}
                        </ToggleGroup>
                    ) : (
                        <Text size="sm" weight="semibold" render={<span className="m-0" />}>
                            {KIND_LABELS[rule.kind]}
                        </Text>
                    )}
                </div>
                {blockedNote && (
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        {blockedNote}
                    </Text>
                )}
            </div>
        )
    }

    return (
        <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2">
                <span className="text-secondary text-sm">{LEAD_IN}</span>
                {isNew ? (
                    <LemonSegmentedButton size="xsmall" value={rule.kind} onChange={updateKind} options={options} />
                ) : (
                    <span className="text-sm font-semibold">{KIND_LABELS[rule.kind]}</span>
                )}
            </div>
            {blockedNote && <p className="m-0 text-xs text-secondary">{blockedNote}</p>}
        </div>
    )
}
