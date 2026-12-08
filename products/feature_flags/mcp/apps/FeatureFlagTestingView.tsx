import type { ReactElement, ReactNode } from 'react'

import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Heading, Text } from '@posthog/quill'

import { PropertyFilterList, type PropertyFilter } from './PropertyFilterList'

// Matches SUPER_CONDITION_INDEX in rust/feature-flags/src/api/types.rs: the early-access
// enrollment super condition has no position among the zero-based release conditions.
export const SUPER_CONDITION_INDEX = -1
// Matches HOLDOUT_CONDITION_INDEX in rust/feature-flags/src/api/types.rs: the holdout has no
// position among the zero-based release conditions either.
export const HOLDOUT_CONDITION_INDEX = -2

const SYNTHETIC_CONDITION_LABELS: Record<number, string> = {
    [SUPER_CONDITION_INDEX]: 'Early access enrollment',
    [HOLDOUT_CONDITION_INDEX]: 'Holdout',
}

export interface ConditionAnalysis {
    index: number
    matched: boolean
    rollout_percentage: number
    variant?: string | null
    properties?: Array<{ key: string; value: unknown; operator?: string; type?: string }>
    reason?: string
    explanation?: string
}

export interface FeatureFlagTestEvaluationResult {
    flag_key: string
    result: boolean | string
    reason: string
    reason_description?: string | null
    condition_index: number | null
    payload: unknown | null
    person_properties: Record<string, unknown>
    conditions: ConditionAnalysis[]
}

// Keep the original name for backward compatibility with the generated UI app
export type FeatureFlagTestingData = FeatureFlagTestEvaluationResult

export interface FeatureFlagTestingViewProps {
    flag: FeatureFlagTestingData
}

const REASON_LABELS: Record<string, string> = {
    condition_match: 'Matched a release condition',
    no_condition_match: 'Matched no release condition',
    no_condition_match_groups_not_evaluated:
        'Matched no person condition. Group conditions were skipped because no group was given.',
    no_condition_match_cohort_not_evaluated:
        "Matched no release condition, but a cohort in it can't be fully checked here",
    out_of_rollout_bound: 'Matched a release condition, but fell outside its rollout percentage',
    no_group_type: 'The flag targets groups, and no group was given',
    holdout_condition_value: 'In the holdout group',
    super_condition_value: 'Enrolled through early access',
    flag_disabled: 'The flag is off',
    disabled: 'The flag is off',
    missing_dependency: 'A flag this one depends on is missing',
    flag_not_found:
        "Test evaluation can't see this flag. It's off, it evaluates on the client only, or it was deleted.",
}

export function reasonLabel(reason: string): string {
    return REASON_LABELS[reason] ?? reason
}

function optedOutOfEarlyAccess(flag: FeatureFlagTestingData): boolean {
    return flag.reason === 'super_condition_value' && flag.result === false
}

function showsMatchedCondition(flag: FeatureFlagTestingData): boolean {
    if (optedOutOfEarlyAccess(flag)) {
        return false
    }
    return flag.condition_index !== null || flag.reason === 'holdout_condition_value'
}

function LabeledValue({ label, children }: { label: string; children: ReactNode }): ReactElement {
    return (
        <Text size="sm" className="m-0">
            <Text size="sm" weight="medium" render={<span />}>
                {label}:{' '}
            </Text>
            {children}
        </Text>
    )
}

function MutedValue({ children }: { children: ReactNode }): ReactElement {
    return (
        <Text size="sm" variant="muted" render={<span />}>
            {children}
        </Text>
    )
}

function ConditionCard({ condition }: { condition: ConditionAnalysis }): ReactElement {
    const note = condition.explanation || condition.reason
    return (
        <Card>
            <CardContent>
                <div className="flex items-center gap-2">
                    <Text size="sm" weight="medium" render={<span />}>
                        {`${SYNTHETIC_CONDITION_LABELS[condition.index] ?? `Condition #${condition.index + 1}`}:`}
                    </Text>
                    <Badge variant={condition.matched ? 'success' : 'destructive'}>
                        {condition.matched ? 'Matched' : 'No match'}
                    </Badge>
                    {/* synthetic (enrollment/holdout) entries have no release rollout */}
                    {condition.index >= 0 && <Badge>{condition.rollout_percentage}% rollout</Badge>}
                    {condition.variant && <Badge variant="info">{condition.variant}</Badge>}
                </div>
                {note && (
                    <Text size="sm" variant="muted" className="m-0">
                        {note}
                    </Text>
                )}
                {condition.properties && condition.properties.length > 0 && (
                    <PropertyFilterList filters={condition.properties as PropertyFilter[]} />
                )}
            </CardContent>
        </Card>
    )
}

export function FeatureFlagTestingView({ flag }: FeatureFlagTestingViewProps): ReactElement {
    const getResultBadgeVariant = (): 'success' | 'destructive' | 'info' => {
        if (typeof flag.result === 'boolean') {
            return flag.result ? 'success' : 'destructive'
        }
        return 'info'
    }

    const formatResult = (): string => {
        if (typeof flag.result === 'boolean') {
            return flag.result ? 'True' : 'False'
        }
        return String(flag.result)
    }

    const matchedConditionLabel = (): string => {
        // Reuse the same signal and label map the condition list below uses (a matched entry at
        // the sentinel index) instead of re-deriving "was this enrollment/holdout" from flag.reason.
        const matchedCondition = flag.conditions.find((condition) => condition.matched)
        const syntheticLabel = matchedCondition && SYNTHETIC_CONDITION_LABELS[matchedCondition.index]
        if (syntheticLabel) {
            return syntheticLabel
        }
        // Falls back to flag.reason if the backend hasn't started emitting the synthetic holdout
        // entry yet (the Rust service and this frontend deploy independently).
        if (flag.reason === 'holdout_condition_value') {
            return 'Holdout'
        }
        return `#${flag.condition_index! + 1}`
    }

    return (
        <div className="p-4">
            <div className="flex flex-col gap-2">
                {/* Header */}
                <div className="flex flex-col gap-1">
                    <div className="flex items-center gap-2 flex-wrap">
                        <Heading size="lg" render={<h2 />} className="m-0">
                            {flag.flag_key}
                        </Heading>
                        <Badge>Test result</Badge>
                    </div>
                    <Text size="sm" variant="muted" className="m-0">
                        Feature flag evaluation result for the tested user
                    </Text>
                </div>

                {/* Evaluation Result */}
                <Card>
                    <CardHeader>
                        <CardTitle>Test evaluation results</CardTitle>
                        <CardDescription>
                            This shows how the flag evaluated for the specified user, including which condition matched
                            and the person properties that were considered.
                        </CardDescription>
                    </CardHeader>
                    <CardContent>
                        <div className="flex items-center gap-2">
                            <Text size="sm" weight="medium" render={<span />}>
                                Result:
                            </Text>
                            <Badge variant={getResultBadgeVariant()}>{formatResult()}</Badge>
                        </div>
                        <LabeledValue label="Reason">
                            <MutedValue>
                                {optedOutOfEarlyAccess(flag) ? 'Opted out of early access' : reasonLabel(flag.reason)}
                            </MutedValue>
                        </LabeledValue>
                        {flag.reason_description && (
                            <Text size="sm" variant="muted" className="m-0">
                                {flag.reason_description}
                            </Text>
                        )}
                        {showsMatchedCondition(flag) && (
                            <LabeledValue label="Matched condition">
                                <MutedValue>{matchedConditionLabel()}</MutedValue>
                            </LabeledValue>
                        )}
                        {flag.payload != null && (
                            <LabeledValue label="Payload">
                                <Text size="xs" render={<code />} className="font-mono bg-muted p-1 rounded">
                                    {JSON.stringify(flag.payload) || 'null'}
                                </Text>
                            </LabeledValue>
                        )}
                    </CardContent>
                </Card>

                {/* Person Properties */}
                {Object.keys(flag.person_properties).length > 0 && (
                    <Card>
                        <CardHeader>
                            <CardTitle>Person properties</CardTitle>{' '}
                        </CardHeader>
                        <CardContent>
                            <div className="space-y-1">
                                {Object.entries(flag.person_properties).map(([key, value]) => (
                                    <div key={key} className="flex items-center gap-2">
                                        <Text size="sm" render={<span />} className="font-mono">
                                            {key}:
                                        </Text>
                                        <MutedValue>
                                            {typeof value === 'object' ? String(JSON.stringify(value)) : String(value)}
                                        </MutedValue>
                                    </div>
                                ))}
                            </div>
                        </CardContent>
                    </Card>
                )}

                {/* Condition Analysis */}
                {flag.conditions.length > 0 && (
                    <Card>
                        <CardHeader>
                            <CardTitle>Condition analysis</CardTitle>
                            <CardDescription>Detailed breakdown of how each condition was evaluated</CardDescription>
                        </CardHeader>
                        <CardContent>
                            <div className="flex flex-col gap-1">
                                {flag.conditions.map((condition) => (
                                    <ConditionCard key={condition.index} condition={condition} />
                                ))}
                            </div>
                        </CardContent>
                    </Card>
                )}
            </div>
        </div>
    )
}
