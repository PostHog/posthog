import { IconCheck, IconCopy, IconX } from '@posthog/icons'
import { Button, Card, Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import { SignalSpaceSpecStateEnumApi, type SpaceSpecApi } from 'products/signals/frontend/generated/api.schemas'

import { spaceUserDisplayName } from '../spaceErrors'
import { SpecStateBadge } from './SpecStateBadge'
import { formatSpecEvidenceCount } from './specUtils'

export interface SpaceSpecRowProps {
    spec: SpaceSpecApi
    updating: boolean
    error?: string | null
    onOpen: (specId: string) => void
    onTransitionState: (specId: string, nextState: SignalSpaceSpecStateEnumApi) => void
    onCopyPrompt: (spec: SpaceSpecApi) => void
}

export function SpaceSpecRow({
    spec,
    updating,
    error,
    onOpen,
    onTransitionState,
    onCopyPrompt,
}: SpaceSpecRowProps): JSX.Element {
    const ownerLabel = spec.owner ? spaceUserDisplayName(spec.owner) : 'Unassigned'
    const evidenceLabel = formatSpecEvidenceCount(spec.evidence_count)

    const renderRowActions = (): JSX.Element | null => {
        switch (spec.state) {
            case SignalSpaceSpecStateEnumApi.Proposed:
                return (
                    <>
                        <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            loading={updating}
                            onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Draft)}
                            data-attr="inbox-space-spec-row-accept"
                        >
                            <IconCheck />
                            Accept
                        </Button>
                        <Button
                            type="button"
                            size="sm"
                            variant="default"
                            disabledReason={updating ? 'Updating spec' : undefined}
                            onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Dismissed)}
                            data-attr="inbox-space-spec-row-dismiss"
                        >
                            <IconX />
                            Dismiss
                        </Button>
                    </>
                )
            case SignalSpaceSpecStateEnumApi.Draft:
                return (
                    <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        loading={updating}
                        onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Ready)}
                        data-attr="inbox-space-spec-row-mark-ready"
                    >
                        Mark ready
                    </Button>
                )
            case SignalSpaceSpecStateEnumApi.Ready:
                return (
                    <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => onCopyPrompt(spec)}
                        data-attr="inbox-space-spec-row-copy-agent"
                    >
                        <IconCopy />
                        Copy for my agent
                    </Button>
                )
            case SignalSpaceSpecStateEnumApi.Dismissed:
                return (
                    <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        loading={updating}
                        onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Draft)}
                        data-attr="inbox-space-spec-row-restore"
                    >
                        Restore
                    </Button>
                )
            default:
                return null
        }
    }

    const rowActions = renderRowActions()

    return (
        <Card size="sm" className="@container/spec-row p-0" data-attr="inbox-space-spec-row" data-spec-id={spec.id}>
            <div className="relative flex flex-col gap-2 px-4 py-3 transition-colors hover:bg-fill-hover has-[>button:focus-visible]:ring-2 has-[>button:focus-visible]:ring-inset has-[>button:focus-visible]:ring-ring @min-[38rem]/spec-row:flex-row @min-[38rem]/spec-row:items-center @min-[38rem]/spec-row:justify-between @min-[38rem]/spec-row:gap-4">
                <button
                    type="button"
                    onClick={() => onOpen(spec.id)}
                    className="flex min-w-0 flex-1 cursor-pointer flex-col gap-1.5 bg-transparent p-0 text-left text-card-foreground focus-visible:outline-none after:absolute after:inset-0"
                    data-attr="inbox-space-spec-row-open"
                >
                    <div className="flex min-w-0 items-center gap-2">
                        <SpecStateBadge state={spec.state} />
                        <Text size="sm" weight="medium" render={<span />} className="min-w-0 flex-1 truncate">
                            {spec.title}
                        </Text>
                    </div>
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground">
                        <span className="tabular-nums">{evidenceLabel}</span>
                        <span aria-hidden>·</span>
                        <span className="truncate">{ownerLabel}</span>
                        <span aria-hidden>·</span>
                        <span translate="no" className="shrink-0 tabular-nums">
                            <TZLabel time={spec.created_at} showPopover={false} noStyles />
                        </span>
                    </div>
                </button>
                {rowActions && (
                    <div className="relative z-10 flex shrink-0 flex-wrap items-center gap-1.5">{rowActions}</div>
                )}
            </div>
            {error && (
                <div
                    role="alert"
                    className="border-t border-border px-4 py-2 text-xs text-destructive-foreground"
                    data-attr="inbox-space-spec-row-error"
                >
                    {error}
                </div>
            )}
        </Card>
    )
}
