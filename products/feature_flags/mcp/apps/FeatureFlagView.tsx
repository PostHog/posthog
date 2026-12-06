import type { ReactElement } from 'react'

import { formatDate } from '@posthog/mcp-ui'
import {
    Badge,
    Callout,
    CalloutContent,
    CalloutDescription,
    Card,
    CardContent,
    Heading,
    Separator,
    Text,
    Tooltip,
    TooltipContent,
    TooltipProvider,
    TooltipTrigger,
} from '@posthog/quill'

import { PropertyFilterList, type PropertyFilter } from './PropertyFilterList'
import { RolloutBar } from './RolloutBar'
import { VariantTable, type Variant } from './VariantTable'

export interface ReleaseCondition {
    properties?: PropertyFilter[] | null
    rollout_percentage?: number | null
    variant?: string | null
}

export interface FeatureFlagData {
    id: number
    key: string
    name: string
    description?: string | null
    active: boolean
    filters?: {
        version?: number
        groups?: ReleaseCondition[]
        multivariate?: {
            variants: Array<{ key: string; name?: string; rollout_percentage: number }>
        }
        payloads?: Record<string, unknown> | null
        aggregation_group_type_index?: number | null
    }
    is_remote_configuration?: boolean
    has_encrypted_payloads?: boolean
    evaluation_runtime?: string | null
    tags?: string[]
    updated_at?: string | null
    _posthogUrl?: string
}

export interface FeatureFlagViewProps {
    flag: FeatureFlagData
}

const RUNTIME_LABELS: Record<string, string> = {
    client: 'Evaluates on the client only',
    server: 'Evaluates on the server only',
    all: 'Evaluates on the client and the server',
}

export function conditionRollout(condition: ReleaseCondition): number {
    return condition.rollout_percentage ?? 100
}

export function remoteConfigValue(flag: FeatureFlagData): string {
    const value = flag.filters?.payloads?.['true']
    if (typeof value !== 'string') {
        return JSON.stringify(value ?? null, null, 2)
    }
    try {
        return JSON.stringify(JSON.parse(value), null, 2)
    } catch {
        return value
    }
}

function audienceOf(flag: FeatureFlagData): string {
    return flag.filters?.aggregation_group_type_index != null ? 'groups' : 'users'
}

interface RolloutTooltipInput {
    rollout: number
    variant?: string | null
    isCatchAll: boolean
    isMultivariate: boolean
    audience: string
}

function rolloutTooltip({ rollout, variant, isCatchAll, isMultivariate, audience }: RolloutTooltipInput): string {
    if (isCatchAll) {
        return `${rollout}% of all remaining ${audience}`
    }
    if (variant) {
        return `${rollout}% of matching ${audience} will get ${variant}`
    }
    if (isMultivariate) {
        return `Percentage of ${audience} matching these conditions`
    }
    return `${rollout}% of matching ${audience} will see this flag`
}

interface ReleaseConditionRowProps {
    condition: ReleaseCondition
    index: number
    conditionCount: number
    isMultivariate: boolean
    audience: string
}

function ReleaseConditionRow({
    condition,
    index,
    conditionCount,
    isMultivariate,
    audience,
}: ReleaseConditionRowProps): ReactElement {
    const properties = condition.properties ?? []
    const rollout = conditionRollout(condition)
    const isCatchAll = properties.length === 0 && conditionCount > 1

    return (
        <div className="flex flex-col gap-2">
            {index > 0 && <Separator className="-mx-4 mb-1 w-auto" />}
            {conditionCount > 1 && (
                <Text size="xs" variant="muted" weight="medium" className="m-0 uppercase tracking-wide">
                    {isCatchAll ? 'Else (everyone)' : `Set ${index + 1}`}
                </Text>
            )}
            <RolloutBar
                percentage={rollout}
                tooltip={rolloutTooltip({ rollout, variant: condition.variant, isCatchAll, isMultivariate, audience })}
            />
            {condition.variant && (
                <div className="flex items-center gap-1">
                    <Text size="xs" variant="muted" render={<span />}>
                        Variant override:
                    </Text>
                    <Badge variant="info">{condition.variant}</Badge>
                </div>
            )}
            {properties.length > 0 && <PropertyFilterList filters={properties} />}
        </div>
    )
}

function flagFacts(flag: FeatureFlagData): string[] {
    const runtime = RUNTIME_LABELS[flag.evaluation_runtime ?? '']
    const targetsGroups = flag.filters?.aggregation_group_type_index != null
    return [runtime, targetsGroups ? 'Targets groups, not people' : undefined].filter((fact): fact is string => !!fact)
}

function FlagTitle({ flag }: FeatureFlagViewProps): ReactElement {
    return (
        <div className="flex items-center gap-2 flex-wrap">
            <Heading size="lg" render={<h2 />} className="m-0">
                {flag.key}
            </Heading>
            <Badge variant={flag.active ? 'success' : 'default'}>{flag.active ? 'Active' : 'Inactive'}</Badge>
            {flag.is_remote_configuration && <Badge variant="info">Remote config</Badge>}
        </div>
    )
}

function FlagMeta({ flag }: FeatureFlagViewProps): ReactElement | null {
    if (!flag.tags?.length && !flag.updated_at) {
        return null
    }
    return (
        <div className="flex items-center gap-2 flex-wrap">
            {flag.tags?.map((tag) => (
                <Badge key={tag}>{tag}</Badge>
            ))}
            {flag.updated_at && (
                <Text size="xs" variant="muted" render={<span />}>
                    Last updated {formatDate(flag.updated_at, true)}
                </Text>
            )}
        </div>
    )
}

function FlagHeader({ flag }: FeatureFlagViewProps): ReactElement {
    return (
        <div className="flex flex-col gap-1">
            <FlagTitle flag={flag} />
            {flag.name && (
                <Text size="sm" variant="muted" className="m-0">
                    {flag.name}
                </Text>
            )}
            {flag.description && (
                <Text size="sm" variant="muted" className="m-0">
                    {flag.description}
                </Text>
            )}
            {flagFacts(flag).map((fact) => (
                <Text key={fact} size="xs" variant="muted" className="m-0">
                    {fact}
                </Text>
            ))}
            <FlagMeta flag={flag} />
        </div>
    )
}

function RemoteConfigValue({ flag }: FeatureFlagViewProps): ReactElement {
    return (
        <Card>
            <CardContent>
                <div className="flex flex-col gap-2">
                    <Heading size="sm" render={<h3 />} className="m-0">
                        Value
                    </Heading>
                    {flag.has_encrypted_payloads ? (
                        <Text size="sm" variant="muted" className="m-0">
                            The value is encrypted, so this card can't show it.
                        </Text>
                    ) : (
                        <Text
                            size="xs"
                            render={<pre />}
                            className="m-0 font-mono whitespace-pre-wrap break-all rounded bg-muted p-2"
                        >
                            {remoteConfigValue(flag)}
                        </Text>
                    )}
                    {!flag.active && (
                        <Text size="xs" variant="muted" className="m-0">
                            The flag is off, so apps read null until it's turned on.
                        </Text>
                    )}
                </div>
            </CardContent>
        </Card>
    )
}

function ReleaseConditions({ flag }: FeatureFlagViewProps): ReactElement {
    const groups = flag.filters?.groups ?? []
    const isMultivariate = (flag.filters?.multivariate?.variants.length ?? 0) > 0
    const audience = audienceOf(flag)

    return (
        <Card>
            <CardContent>
                <div className="flex flex-col gap-3">
                    <Tooltip>
                        <TooltipTrigger
                            render={
                                <Heading
                                    size="sm"
                                    render={<h3 />}
                                    className="m-0 cursor-default border-b border-dashed border-muted-foreground self-start"
                                >
                                    Release conditions
                                </Heading>
                            }
                        />
                        <TooltipContent side="bottom">
                            Rules that determine which {audience} see this flag
                        </TooltipContent>
                    </Tooltip>
                    {groups.map((condition, i) => (
                        <ReleaseConditionRow
                            key={i}
                            condition={condition}
                            index={i}
                            conditionCount={groups.length}
                            isMultivariate={isMultivariate}
                            audience={audience}
                        />
                    ))}
                </div>
            </CardContent>
        </Card>
    )
}

export function FeatureFlagView({ flag }: FeatureFlagViewProps): ReactElement {
    const groups = flag.filters?.groups ?? []
    const variants = flag.filters?.multivariate?.variants as Variant[] | undefined
    const usesRules = flag.filters?.version === 2

    return (
        <TooltipProvider>
            <div className="p-4">
                <div className="flex flex-col gap-3">
                    <FlagHeader flag={flag} />

                    {variants && variants.length > 0 && (
                        <Card>
                            <CardContent>
                                <div className="flex flex-col gap-2">
                                    <Heading size="sm" render={<h3 />} className="m-0">
                                        Variants
                                    </Heading>
                                    <VariantTable variants={variants} />
                                </div>
                            </CardContent>
                        </Card>
                    )}

                    {usesRules && (
                        <Callout tone="info">
                            <CalloutContent>
                                <CalloutDescription>
                                    This card doesn't show targeting for flags that use rules.
                                </CalloutDescription>
                            </CalloutContent>
                        </Callout>
                    )}

                    {flag.is_remote_configuration ? (
                        <RemoteConfigValue flag={flag} />
                    ) : (
                        groups.length > 0 && <ReleaseConditions flag={flag} />
                    )}
                </div>
            </div>
        </TooltipProvider>
    )
}
