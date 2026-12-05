import type { ReactElement } from 'react'

import { formatDate } from '@posthog/mcp-ui'
import { Badge, Card, CardContent, Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@posthog/quill'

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
    }
    tags?: string[]
    updated_at?: string | null
    _posthogUrl?: string
}

export interface FeatureFlagViewProps {
    flag: FeatureFlagData
}

export function conditionRollout(condition: ReleaseCondition): number {
    return condition.rollout_percentage ?? 100
}

interface RolloutTooltipInput {
    rollout: number
    variant?: string | null
    isCatchAll: boolean
    isMultivariate: boolean
}

function rolloutTooltip({ rollout, variant, isCatchAll, isMultivariate }: RolloutTooltipInput): string {
    if (isCatchAll) {
        return `${rollout}% of all remaining users`
    }
    if (variant) {
        return `${rollout}% of matching users will get ${variant}`
    }
    if (isMultivariate) {
        return 'Percentage of users matching these conditions'
    }
    return `${rollout}% of matching users will see this flag`
}

interface ReleaseConditionRowProps {
    condition: ReleaseCondition
    index: number
    conditionCount: number
    isMultivariate: boolean
}

function ReleaseConditionRow({
    condition,
    index,
    conditionCount,
    isMultivariate,
}: ReleaseConditionRowProps): ReactElement {
    const properties = condition.properties ?? []
    const rollout = conditionRollout(condition)
    const isCatchAll = properties.length === 0 && conditionCount > 1

    return (
        <div className="flex flex-col gap-2">
            {index > 0 && <div className="border-t -mx-4 mb-1" />}
            {conditionCount > 1 && (
                <span className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    {isCatchAll ? 'Else (everyone)' : `Set ${index + 1}`}
                </span>
            )}
            <RolloutBar
                percentage={rollout}
                tooltip={rolloutTooltip({ rollout, variant: condition.variant, isCatchAll, isMultivariate })}
            />
            {condition.variant && (
                <div className="flex items-center gap-1">
                    <span className="text-xs text-muted-foreground">Variant override:</span>
                    <Badge variant="info">{condition.variant}</Badge>
                </div>
            )}
            {properties.length > 0 && <PropertyFilterList filters={properties} />}
        </div>
    )
}

function FlagHeader({ flag }: FeatureFlagViewProps): ReactElement {
    return (
        <div className="flex flex-col gap-1">
            <div className="flex items-center gap-2 flex-wrap">
                <span className="text-lg font-semibold">{flag.key}</span>
                <Badge variant={flag.active ? 'success' : 'default'}>{flag.active ? 'Active' : 'Inactive'}</Badge>
            </div>
            {flag.name && <span className="text-sm text-muted-foreground">{flag.name}</span>}
            {flag.description && <span className="text-sm text-muted-foreground">{flag.description}</span>}
            {(flag.tags?.length || flag.updated_at) && (
                <div className="flex items-center gap-2 flex-wrap">
                    {flag.tags?.map((tag) => (
                        <Badge key={tag}>{tag}</Badge>
                    ))}
                    {flag.updated_at && (
                        <span className="text-xs text-muted-foreground">
                            Last updated {formatDate(flag.updated_at, true)}
                        </span>
                    )}
                </div>
            )}
        </div>
    )
}

export function FeatureFlagView({ flag }: FeatureFlagViewProps): ReactElement {
    const groups = flag.filters?.groups ?? []
    const variants = flag.filters?.multivariate?.variants as Variant[] | undefined
    const isMultivariate = variants && variants.length > 0
    const usesRules = flag.filters?.version === 2

    return (
        <TooltipProvider>
            <div className="p-4">
                <div className="flex flex-col gap-3">
                    <FlagHeader flag={flag} />

                    {/* Variants */}
                    {isMultivariate && (
                        <Card>
                            <CardContent>
                                <div className="flex flex-col gap-2">
                                    <span className="text-sm font-semibold">Variants</span>
                                    <VariantTable variants={variants} />
                                </div>
                            </CardContent>
                        </Card>
                    )}

                    {usesRules && (
                        <span className="text-sm text-muted-foreground">
                            This card doesn't show targeting for flags that use rules.
                        </span>
                    )}

                    {/* Release conditions */}
                    {groups.length > 0 && (
                        <Card>
                            <CardContent>
                                <div className="flex flex-col gap-3">
                                    <Tooltip>
                                        <TooltipTrigger
                                            render={
                                                <span className="text-sm font-semibold cursor-default border-b border-dashed border-muted-foreground self-start">
                                                    Release conditions
                                                </span>
                                            }
                                        />
                                        <TooltipContent side="bottom">
                                            Rules that determine which users see this flag
                                        </TooltipContent>
                                    </Tooltip>
                                    {groups.map((condition, i) => (
                                        <ReleaseConditionRow
                                            key={i}
                                            condition={condition}
                                            index={i}
                                            conditionCount={groups.length}
                                            isMultivariate={!!isMultivariate}
                                        />
                                    ))}
                                </div>
                            </CardContent>
                        </Card>
                    )}
                </div>
            </div>
        </TooltipProvider>
    )
}
