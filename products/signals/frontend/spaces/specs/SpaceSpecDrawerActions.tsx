import { IconCheck, IconCopy, IconEllipsis, IconX } from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@posthog/quill'

import { SignalSpaceSpecStateEnumApi, type SpaceSpecApi } from 'products/signals/frontend/generated/api.schemas'

export interface SpaceSpecDrawerActionsProps {
    spec: SpaceSpecApi
    updating: boolean
    onTransitionState: (specId: string, nextState: SignalSpaceSpecStateEnumApi, source: 'drawer') => void
    onCopyPrompt: (spec: SpaceSpecApi, source: 'drawer') => void
}

interface MoreMenuAction {
    label: string
    nextState: SignalSpaceSpecStateEnumApi
    dataAttr: string
}

export function SpaceSpecDrawerActions({
    spec,
    updating,
    onTransitionState,
    onCopyPrompt,
}: SpaceSpecDrawerActionsProps): JSX.Element | null {
    const disabledReason = updating ? 'Updating spec' : undefined

    const renderDismissButton = (): JSX.Element => (
        <Button
            type="button"
            variant="outline"
            disabledReason={disabledReason}
            onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Dismissed, 'drawer')}
            data-attr="inbox-space-spec-drawer-dismiss"
        >
            <IconX />
            Dismiss
        </Button>
    )

    const renderMoreMenu = (primaryItem: MoreMenuAction, secondaryItem?: MoreMenuAction): JSX.Element => (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button
                        type="button"
                        size="icon"
                        variant="outline"
                        aria-label="More actions"
                        tooltip="More actions"
                        disabledReason={disabledReason}
                        data-attr="inbox-space-spec-drawer-more"
                    />
                }
            >
                <IconEllipsis />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
                <DropdownMenuItem
                    onClick={() => onTransitionState(spec.id, primaryItem.nextState, 'drawer')}
                    data-attr={primaryItem.dataAttr}
                >
                    {primaryItem.label}
                </DropdownMenuItem>
                {secondaryItem && (
                    <DropdownMenuItem
                        onClick={() => onTransitionState(spec.id, secondaryItem.nextState, 'drawer')}
                        data-attr={secondaryItem.dataAttr}
                    >
                        {secondaryItem.label}
                    </DropdownMenuItem>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )

    switch (spec.state) {
        case SignalSpaceSpecStateEnumApi.Proposed:
            return (
                <div className="flex flex-wrap items-center gap-2">
                    {renderDismissButton()}
                    <Button
                        type="button"
                        variant="primary"
                        loading={updating}
                        onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Draft, 'drawer')}
                        data-attr="inbox-space-spec-drawer-accept"
                    >
                        <IconCheck />
                        Accept
                    </Button>
                </div>
            )
        case SignalSpaceSpecStateEnumApi.Draft:
            return (
                <div className="flex flex-wrap items-center gap-2">
                    {renderDismissButton()}
                    <Button
                        type="button"
                        variant="primary"
                        loading={updating}
                        onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Ready, 'drawer')}
                        data-attr="inbox-space-spec-drawer-mark-ready"
                    >
                        Mark ready
                    </Button>
                </div>
            )
        case SignalSpaceSpecStateEnumApi.Ready:
            return (
                <div className="flex flex-wrap items-center gap-2">
                    {renderMoreMenu(
                        {
                            label: 'Move back to draft',
                            nextState: SignalSpaceSpecStateEnumApi.Draft,
                            dataAttr: 'inbox-space-spec-drawer-back-to-draft',
                        },
                        {
                            label: 'Mark done',
                            nextState: SignalSpaceSpecStateEnumApi.Done,
                            dataAttr: 'inbox-space-spec-drawer-mark-done',
                        }
                    )}
                    <Button
                        type="button"
                        variant="primary"
                        onClick={() => onCopyPrompt(spec, 'drawer')}
                        data-attr="inbox-space-spec-drawer-copy-agent"
                    >
                        <IconCopy />
                        Copy for my agent
                    </Button>
                </div>
            )
        case SignalSpaceSpecStateEnumApi.Building:
            return (
                <div className="flex flex-wrap items-center gap-2">
                    {renderMoreMenu({
                        label: 'Move back to ready',
                        nextState: SignalSpaceSpecStateEnumApi.Ready,
                        dataAttr: 'inbox-space-spec-drawer-back-to-ready',
                    })}
                    <Button
                        type="button"
                        variant="primary"
                        loading={updating}
                        onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Done, 'drawer')}
                        data-attr="inbox-space-spec-drawer-mark-done"
                    >
                        <IconCheck />
                        Mark done
                    </Button>
                </div>
            )
        case SignalSpaceSpecStateEnumApi.Dismissed:
            return (
                <Button
                    type="button"
                    variant="primary"
                    loading={updating}
                    onClick={() => onTransitionState(spec.id, SignalSpaceSpecStateEnumApi.Draft, 'drawer')}
                    data-attr="inbox-space-spec-drawer-restore"
                >
                    Restore to draft
                </Button>
            )
        default:
            return null
    }
}
