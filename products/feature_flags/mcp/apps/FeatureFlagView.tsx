import type { ReactElement } from 'react'

import { formatDate } from '@posthog/mcp-ui'
import {
    Badge,
    Callout,
    CalloutContent,
    CalloutDescription,
    Card,
    CardContent,
    cn,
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
    aggregation_group_type_index?: number | null
}

export interface LinkedExperiment {
    id: number
    name?: string | null
    is_running?: boolean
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
            variants?: Array<{ key: string; name?: string; rollout_percentage: number }>
        }
        payloads?: Record<string, unknown> | null
        aggregation_group_type_index?: number | null
        feature_enrollment?: boolean | null
    }
    is_remote_configuration?: boolean
    has_encrypted_payloads?: boolean
    evaluation_runtime?: string | null
    tags?: string[]
    updated_at?: string | null
    last_called_at?: string | null
    experiment_set?: number[] | null
    experiment_set_metadata?: LinkedExperiment[] | null
    found?: boolean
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

export function hasPayloadValue(value: unknown): boolean {
    return value !== undefined && value !== null && value !== ''
}

export function formatPayload(value: unknown): string {
    if (typeof value !== 'string') {
        return JSON.stringify(value ?? null, null, 2)
    }
    try {
        return JSON.stringify(JSON.parse(value), null, 2)
    } catch {
        return value
    }
}

export function remoteConfigValue(flag: FeatureFlagData): string {
    return formatPayload(flag.filters?.payloads?.['true'])
}

type Audience = 'users' | 'groups'

export function conditionAudience(condition: ReleaseCondition, flagLevel: number | null | undefined): Audience {
    const index = 'aggregation_group_type_index' in condition ? condition.aggregation_group_type_index : flagLevel
    return index != null ? 'groups' : 'users'
}

function flagAudiences(flag: FeatureFlagData): Set<Audience> {
    const flagLevel = flag.filters?.aggregation_group_type_index
    const groups = flag.filters?.groups ?? []
    if (groups.length === 0) {
        return new Set([conditionAudience({}, flagLevel)])
    }
    return new Set(groups.map((condition) => conditionAudience(condition, flagLevel)))
}

function audienceLabel(audiences: Set<Audience>): string {
    if (audiences.size > 1) {
        return 'users and groups'
    }
    return audiences.has('groups') ? 'groups' : 'users'
}

function targetingFact(audiences: Set<Audience>): string | undefined {
    if (audiences.size > 1) {
        return 'Targets people in some sets and groups in others'
    }
    return audiences.has('groups') ? 'Targets groups, not people' : undefined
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
    return [runtime, targetingFact(flagAudiences(flag)), lastCalled(flag)].filter((fact): fact is string => !!fact)
}

function lastCalled(flag: FeatureFlagData): string | null {
    if (flag.last_called_at === null) {
        return 'Not called yet'
    }
    return flag.last_called_at ? `Last called ${formatDate(flag.last_called_at, true)}` : null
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

function experimentNote(flag: FeatureFlagData): string | null {
    const names = (flag.experiment_set_metadata ?? []).map((experiment) => experiment.name).filter(Boolean)
    if (names.length === 1) {
        return `This flag belongs to the experiment "${names[0]}". Changing the flag changes the experiment.`
    }
    if (names.length > 1) {
        return `This flag belongs to ${names.length} experiments: ${names.join(', ')}. Changing the flag changes them.`
    }
    if (flag.experiment_set?.length) {
        return 'This flag belongs to an experiment. Changing the flag changes the experiment.'
    }
    return null
}

function InfoNote({ children }: { children: string }): ReactElement {
    return (
        <Callout tone="info">
            <CalloutContent>
                <CalloutDescription>{children}</CalloutDescription>
            </CalloutContent>
        </Callout>
    )
}

function CodeValue({ children }: { children: string }): ReactElement {
    return (
        <Text size="xs" render={<pre />} className="m-0 font-mono whitespace-pre-wrap break-all rounded bg-muted p-2">
            {children}
        </Text>
    )
}

function RemoteConfigValue({ flag }: FeatureFlagViewProps): ReactElement {
    const value = flag.filters?.payloads?.['true']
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
                    ) : hasPayloadValue(value) ? (
                        <CodeValue>{remoteConfigValue(flag)}</CodeValue>
                    ) : (
                        <Text size="sm" variant="muted" className="m-0">
                            No value is set yet, so apps read null.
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

function BooleanPayload({ flag }: FeatureFlagViewProps): ReactElement | null {
    const value = flag.filters?.payloads?.['true']
    if (!hasPayloadValue(value)) {
        return null
    }
    return (
        <Card>
            <CardContent>
                <div className="flex flex-col gap-2">
                    <Heading size="sm" render={<h3 />} className="m-0">
                        Payload
                    </Heading>
                    {flag.has_encrypted_payloads ? (
                        <Text size="sm" variant="muted" className="m-0">
                            The payload is encrypted, so this card can't show it.
                        </Text>
                    ) : (
                        <CodeValue>{formatPayload(value)}</CodeValue>
                    )}
                    <Text size="xs" variant="muted" className="m-0">
                        Apps get this value along with the flag when it's on for them.
                    </Text>
                </div>
            </CardContent>
        </Card>
    )
}

function VariantPayloads({ flag }: FeatureFlagViewProps): ReactElement | null {
    const payloads = flag.filters?.payloads ?? {}
    const withPayload = (flag.filters?.multivariate?.variants ?? []).filter((variant) =>
        hasPayloadValue(payloads[variant.key])
    )
    if (withPayload.length === 0) {
        return null
    }
    return (
        <div className="flex flex-col gap-2">
            <Text size="sm" weight="medium" className="m-0">
                Payloads
            </Text>
            {flag.has_encrypted_payloads ? (
                <Text size="sm" variant="muted" className="m-0">
                    The payloads are encrypted, so this card can't show them.
                </Text>
            ) : (
                withPayload.map((variant) => (
                    <div key={variant.key} className="flex flex-col gap-1">
                        <Text size="xs" className="m-0 font-mono">
                            {variant.key}
                        </Text>
                        <CodeValue>{formatPayload(payloads[variant.key])}</CodeValue>
                    </div>
                ))
            )}
        </div>
    )
}

function ConditionsHeading({ audience }: { audience: string }): ReactElement {
    return (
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
            <TooltipContent side="bottom">Rules that determine which {audience} see this flag</TooltipContent>
        </Tooltip>
    )
}

function noConditionsNote(flag: FeatureFlagData): string {
    if (flag.active && flag.filters?.feature_enrollment) {
        return 'This flag has no release conditions, so only people who opt in through early access get it.'
    }
    return 'This flag has no release conditions, so it matches nobody.'
}

function ReleaseConditions({ flag }: FeatureFlagViewProps): ReactElement {
    const groups = flag.filters?.groups ?? []
    const isMultivariate = (flag.filters?.multivariate?.variants?.length ?? 0) > 0
    const flagLevel = flag.filters?.aggregation_group_type_index

    return (
        <Card>
            <CardContent>
                <div className="flex flex-col gap-3">
                    <ConditionsHeading audience={audienceLabel(flagAudiences(flag))} />
                    {groups.length === 0 && (
                        <Text size="sm" variant="muted" className="m-0">
                            {noConditionsNote(flag)}
                        </Text>
                    )}
                    {groups.length > 0 && !flag.active && (
                        <Text size="sm" variant="muted" className="m-0">
                            The flag is off, so nobody gets it until it's turned on.
                        </Text>
                    )}
                    {groups.length > 0 && (
                        <div className={cn('flex flex-col gap-3', !flag.active && 'opacity-50')}>
                            {groups.map((condition, i) => (
                                <ReleaseConditionRow
                                    key={i}
                                    condition={condition}
                                    index={i}
                                    conditionCount={groups.length}
                                    isMultivariate={isMultivariate}
                                    audience={conditionAudience(condition, flagLevel)}
                                />
                            ))}
                        </div>
                    )}
                </div>
            </CardContent>
        </Card>
    )
}

function MissingFlag({ flag }: FeatureFlagViewProps): ReactElement {
    return (
        <div className="p-4">
            <div className="flex flex-col gap-1">
                <Heading size="lg" render={<h2 />} className="m-0">
                    {flag.key}
                </Heading>
                <Text size="sm" variant="muted" className="m-0">
                    No feature flag has this key in this project.
                </Text>
            </div>
        </div>
    )
}

export function FeatureFlagView({ flag }: FeatureFlagViewProps): ReactElement {
    if (flag.found === false) {
        return <MissingFlag flag={flag} />
    }

    const variants = (flag.filters?.multivariate?.variants ?? []) as Variant[]
    const usesRules = flag.filters?.version === 2
    const note = experimentNote(flag)
    const showConditions = !flag.is_remote_configuration && !usesRules && Array.isArray(flag.filters?.groups)

    return (
        <TooltipProvider>
            <div className="p-4">
                <div className="flex flex-col gap-3">
                    <FlagHeader flag={flag} />

                    {note && <InfoNote>{note}</InfoNote>}

                    {variants.length > 0 && (
                        <Card>
                            <CardContent>
                                <div className="flex flex-col gap-2">
                                    <Heading size="sm" render={<h3 />} className="m-0">
                                        Variants
                                    </Heading>
                                    <VariantTable variants={variants} />
                                    <VariantPayloads flag={flag} />
                                </div>
                            </CardContent>
                        </Card>
                    )}

                    {usesRules && <InfoNote>This card doesn't show targeting for flags that use rules.</InfoNote>}

                    {flag.is_remote_configuration && <RemoteConfigValue flag={flag} />}

                    {showConditions && <ReleaseConditions flag={flag} />}

                    {!flag.is_remote_configuration && variants.length === 0 && <BooleanPayload flag={flag} />}
                </div>
            </div>
        </TooltipProvider>
    )
}
