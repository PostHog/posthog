import { useValues } from 'kea'

import { IconEllipsis } from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger, cn } from '@posthog/quill'

import { todayShellLogic } from '~/layout/today/todayShellLogic'

import { ReportDetailAction } from './ReportDetailActions'
import { QuillReportClaim } from './useQuillReportClaim'

const INLINE_ACTION_LIMIT = 2
// The owner in the fact line holds the take-over action, so the action list does not repeat it.
const OWNER_ACTION_KEYS = ['takeover']

function partitionFactActions(
    actions: ReportDetailAction[],
    phoneLayout: boolean
): {
    inlineActions: ReportDetailAction[]
    menuActions: ReportDetailAction[]
    resolveAction: ReportDetailAction | undefined
} {
    const listed = actions.filter((action) => !OWNER_ACTION_KEYS.includes(action.key))
    if (phoneLayout) {
        return { inlineActions: [], menuActions: listed, resolveAction: undefined }
    }
    const resolveAction = listed.find((action) => action.key === 'resolve')
    const otherActions = resolveAction ? listed.filter((action) => action.key !== 'resolve') : listed
    const inlineLimit = resolveAction ? INLINE_ACTION_LIMIT - 1 : INLINE_ACTION_LIMIT
    return {
        inlineActions: otherActions.slice(0, inlineLimit),
        menuActions: otherActions.slice(inlineLimit),
        resolveAction,
    }
}

function phoneClaimMenuItems(claim: QuillReportClaim): { key: string; label: string; onClick: () => void }[] {
    const items: { key: string; label: string; onClick: () => void }[] = []
    if (claim.canClaim) {
        items.push({ key: 'claim', label: 'Claim', onClick: claim.claim })
    }
    if (claim.canUnclaim) {
        items.push({ key: 'unclaim', label: 'Unclaim', onClick: claim.unclaim })
    }
    if (claim.canTakeOver) {
        items.push({ key: 'takeover', label: 'Take over', onClick: claim.takeOver })
    }
    return items
}

function FactActionButton({
    action,
    variant,
}: {
    action: ReportDetailAction
    variant: 'primary' | 'outline' | 'link-muted'
}): JSX.Element {
    return (
        <Button
            size="sm"
            variant={variant}
            loading={action.loading}
            // A disabled action explains only why it is unavailable, not what it would do.
            tooltip={action.disabledReason ? undefined : action.tooltip}
            disabledReason={action.disabledReason}
            onClick={action.onClick}
            data-attr={`inbox-report-action-${action.key}`}
        >
            {action.label}
        </Button>
    )
}

export function QuillReportFactActions({
    claim,
    actions,
}: {
    claim: QuillReportClaim
    actions: ReportDetailAction[]
}): JSX.Element {
    const { phoneLayout } = useValues(todayShellLogic)
    const { inlineActions, menuActions, resolveAction } = partitionFactActions(actions, phoneLayout)
    // A phone has no room for the Claim button, so the claim actions join the other actions in the menu.
    const claimMenuItems = phoneLayout ? phoneClaimMenuItems(claim) : []

    return (
        <div
            className={cn(
                'flex shrink-0 items-center gap-0.5 self-start',
                // Pull transparent link padding to the edge only when the trailing button has no filled box.
                resolveAction ? '-ms-2' : '-mx-2'
            )}
        >
            {!phoneLayout && claim.canClaim && (
                <Button
                    size="sm"
                    variant="link-muted"
                    loading={claim.saving}
                    onClick={claim.claim}
                    tooltip="Claim this report (U)"
                    data-attr="inbox-report-claim"
                >
                    Claim
                </Button>
            )}
            {inlineActions.map((action) => (
                <FactActionButton
                    key={action.key}
                    action={action}
                    variant={action.primary ? 'outline' : 'link-muted'}
                />
            ))}
            {menuActions.length + claimMenuItems.length > 0 && (
                <DropdownMenu>
                    <DropdownMenuTrigger
                        render={
                            <Button
                                size="icon-sm"
                                variant="link-muted"
                                aria-label="More actions"
                                tooltip="More actions"
                                data-attr="inbox-report-more-actions"
                            />
                        }
                    >
                        <IconEllipsis />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        {claimMenuItems.map((item) => (
                            <DropdownMenuItem
                                key={item.key}
                                disabledReason={claim.saving ? 'Working…' : undefined}
                                onClick={item.onClick}
                                data-attr={`inbox-report-action-${item.key}`}
                            >
                                {item.label}
                            </DropdownMenuItem>
                        ))}
                        {menuActions.map((action) => (
                            <DropdownMenuItem
                                key={action.key}
                                disabledReason={action.loading ? 'Working…' : action.disabledReason}
                                onClick={action.onClick}
                                data-attr={`inbox-report-action-${action.key}`}
                            >
                                {action.icon}
                                {action.label}
                            </DropdownMenuItem>
                        ))}
                    </DropdownMenuContent>
                </DropdownMenu>
            )}
            {resolveAction && <FactActionButton action={resolveAction} variant="primary" />}
        </div>
    )
}
