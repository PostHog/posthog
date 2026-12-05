import { useActions, useValues } from 'kea'
import { FormEvent } from 'react'

import { IconFolderOpen } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Checkbox,
    Credenza,
    CredenzaBody,
    CredenzaClose,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    DropdownMenuItem,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Skeleton,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SignalReport } from '../../inbox/types'
import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import { firstLine } from '../spaceErrors'
import { spacesListLogic } from '../spacesListLogic'
import { inboxSpacesUrl } from '../spaceUrls'
import {
    openReportSpacesDialog,
    reportSpacesDialogLogic,
    SPACE_MEMBERSHIP_PENDING_REASON,
} from './reportSpacesDialogLogic'
import type { ReportSpacesDialogSurface } from './spaceReportsAnalytics'

export interface ReportSpacesDialogProps {
    surface: ReportSpacesDialogSurface
}

function ReportSpacesDialogContent(): JSX.Element {
    const { isOpen, reportTitle, selectedSpaceIds, saving, saveError, hasChanges } = useValues(reportSpacesDialogLogic)
    const { closeDialog, toggleSpace, saveReportSpaces } = useActions(reportSpacesDialogLogic)
    const { spaces, spacesLoaded, spacesLoading, spacesResponseLoading, spacesUnavailable } = useValues(spacesListLogic)
    const { loadSpaces } = useActions(spacesListLogic)

    const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
        event.preventDefault()
        saveReportSpaces()
    }

    const saveDisabledReason =
        (!spacesLoaded && !spacesUnavailable) || (spacesLoading && spaces.length === 0)
            ? 'Loading spaces'
            : spacesUnavailable && spaces.length === 0
              ? 'Load spaces to save changes'
              : spaces.length === 0
                ? 'No spaces available'
                : !hasChanges
                  ? 'No changes to save'
                  : undefined

    return (
        <Credenza
            open={isOpen}
            onOpenChange={(open: boolean) => {
                if (!open) {
                    closeDialog()
                }
            }}
        >
            <CredenzaContent data-attr="inbox-report-spaces-dialog">
                <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
                    <CredenzaHeader>
                        <CredenzaTitle>Add to space</CredenzaTitle>
                        <CredenzaDescription className="truncate">{reportTitle}</CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody>
                        <div className="flex min-w-0 flex-col gap-3">
                            {saveError && (
                                <Callout tone="destructive" role="alert" data-attr="inbox-report-spaces-error">
                                    <CalloutIcon />
                                    <CalloutContent>
                                        <CalloutDescription>{saveError}</CalloutDescription>
                                    </CalloutContent>
                                </Callout>
                            )}

                            {(!spacesLoaded && !spacesUnavailable) || (spacesLoading && spaces.length === 0) ? (
                                <div className="flex flex-col gap-2" aria-busy="true" aria-label="Loading spaces">
                                    {[0, 1, 2].map((row) => (
                                        <Skeleton key={row} className="h-10 w-full rounded-md" />
                                    ))}
                                </div>
                            ) : spacesUnavailable && spaces.length === 0 ? (
                                <Empty className="py-6" data-attr="inbox-report-spaces-load-error">
                                    <EmptyHeader>
                                        <EmptyTitle>Spaces didn&apos;t load</EmptyTitle>
                                        <EmptyDescription>Check your connection and try again.</EmptyDescription>
                                    </EmptyHeader>
                                    <EmptyContent>
                                        <Button
                                            type="button"
                                            variant="outline"
                                            loading={spacesResponseLoading}
                                            onClick={() => loadSpaces()}
                                            data-attr="inbox-report-spaces-retry"
                                        >
                                            Try again
                                        </Button>
                                    </EmptyContent>
                                </Empty>
                            ) : spaces.length === 0 ? (
                                <Empty className="py-6" data-attr="inbox-report-spaces-empty">
                                    <EmptyHeader>
                                        <EmptyTitle>No spaces yet</EmptyTitle>
                                        <EmptyDescription>
                                            Create a space first to organize reports by product area.
                                        </EmptyDescription>
                                    </EmptyHeader>
                                    <EmptyContent>
                                        <Button
                                            type="button"
                                            variant="outline"
                                            nativeButton={false}
                                            render={<LinkPrimitive to={inboxSpacesUrl()} />}
                                            onClick={() => closeDialog()}
                                            data-attr="inbox-report-spaces-go-to-spaces"
                                        >
                                            Go to spaces
                                        </Button>
                                    </EmptyContent>
                                </Empty>
                            ) : (
                                <>
                                    {spacesUnavailable && (
                                        <Callout
                                            tone="destructive"
                                            role="alert"
                                            data-attr="inbox-report-spaces-refresh-error"
                                        >
                                            <CalloutIcon />
                                            <CalloutContent>
                                                <CalloutDescription>
                                                    Couldn&apos;t refresh spaces. Showing the last loaded list.
                                                </CalloutDescription>
                                            </CalloutContent>
                                            <CalloutActions>
                                                <Button
                                                    type="button"
                                                    variant="outline"
                                                    size="sm"
                                                    loading={spacesResponseLoading}
                                                    onClick={() => loadSpaces()}
                                                    data-attr="inbox-report-spaces-refresh-retry"
                                                >
                                                    Try again
                                                </Button>
                                            </CalloutActions>
                                        </Callout>
                                    )}
                                    <div className="flex min-w-0 flex-col gap-1" role="group" aria-label="Spaces">
                                        {spaces.map((space) => {
                                            const checked = selectedSpaceIds.includes(space.id)
                                            const summary = firstLine(space.description)
                                            return (
                                                <div
                                                    key={space.id}
                                                    className="flex min-w-0 max-w-full items-start overflow-hidden rounded-md px-2 py-2 transition-colors hover:bg-fill-hover [&_[data-slot=control-label]]:w-full [&_[data-slot=control-label]]:max-w-full [&_[data-slot=control-label]]:min-w-0 [&_[data-slot=control-label-text]]:min-w-0 [&_[data-slot=control-label-text]]:flex-1 [&_[data-slot=control-label-text]]:overflow-hidden"
                                                    data-attr="inbox-report-spaces-option"
                                                    data-space-id={space.id}
                                                >
                                                    <Checkbox
                                                        checked={checked}
                                                        onCheckedChange={() => toggleSpace(space.id)}
                                                        disabledReason={saving ? 'Saving spaces' : undefined}
                                                        data-attr="inbox-report-spaces-checkbox"
                                                    >
                                                        <span className="flex min-w-0 flex-col">
                                                            <Text
                                                                size="sm"
                                                                weight="medium"
                                                                render={<span />}
                                                                className="block truncate"
                                                            >
                                                                {space.name}
                                                            </Text>
                                                            {summary && (
                                                                <Text
                                                                    size="xs"
                                                                    variant="muted"
                                                                    render={<span />}
                                                                    className="block truncate"
                                                                >
                                                                    {summary}
                                                                </Text>
                                                            )}
                                                        </span>
                                                    </Checkbox>
                                                </div>
                                            )
                                        })}
                                    </div>
                                </>
                            )}
                        </div>
                    </CredenzaBody>
                    <CredenzaFooter>
                        <CredenzaClose
                            render={<Button type="button" variant="outline" data-attr="inbox-report-spaces-cancel" />}
                        >
                            Cancel
                        </CredenzaClose>
                        <Button
                            type="submit"
                            variant="primary"
                            loading={saving}
                            disabledReason={saveDisabledReason}
                            data-attr="inbox-report-spaces-save"
                        >
                            Save
                        </Button>
                    </CredenzaFooter>
                </form>
            </CredenzaContent>
        </Credenza>
    )
}

function ReportSpacesDialogHost({ surface }: ReportSpacesDialogProps): JSX.Element | null {
    const { isOpen, openSurface } = useValues(reportSpacesDialogLogic)

    if (!isOpen || openSurface !== surface) {
        return null
    }
    return <ReportSpacesDialogContent />
}

export function ReportSpacesDialog({ surface }: ReportSpacesDialogProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    if (!spacesEnabled) {
        return null
    }
    return <ReportSpacesDialogHost surface={surface} />
}

export function ReportSpaceRowActions({
    report,
    layout,
    onRemoveFromSpace,
}: {
    report: SignalReport
    layout: 'inline' | 'menu'
    onRemoveFromSpace?: () => void
}): JSX.Element {
    const { pendingReportIds } = useValues(reportSpacesDialogLogic)
    const disabledReason = pendingReportIds.includes(report.id) ? SPACE_MEMBERSHIP_PENDING_REASON : undefined
    const surface: ReportSpacesDialogSurface = onRemoveFromSpace ? 'space_row' : 'inbox_row'

    if (layout === 'menu') {
        return (
            <>
                <DropdownMenuItem
                    disabledReason={disabledReason}
                    onClick={() => openReportSpacesDialog(report, surface)}
                    data-attr="inbox-report-row-add-to-space"
                >
                    Add to space…
                </DropdownMenuItem>
                {onRemoveFromSpace && (
                    <DropdownMenuItem
                        variant="destructive"
                        disabledReason={disabledReason}
                        onClick={onRemoveFromSpace}
                        data-attr="inbox-report-row-remove-from-space"
                    >
                        Remove from this space
                    </DropdownMenuItem>
                )}
            </>
        )
    }

    return (
        <>
            <Button
                size="sm"
                variant="link-muted"
                disabledReason={disabledReason}
                onClick={() => openReportSpacesDialog(report, surface)}
                data-attr="inbox-report-row-add-to-space"
            >
                Add to space…
            </Button>
            {onRemoveFromSpace && (
                <Button
                    size="sm"
                    variant="link-muted"
                    disabledReason={disabledReason}
                    onClick={onRemoveFromSpace}
                    data-attr="inbox-report-row-remove-from-space"
                >
                    Remove from this space
                </Button>
            )}
        </>
    )
}

export function ReportAddToSpaceMenuItem({ report }: { report: SignalReport }): JSX.Element {
    const { pendingReportIds } = useValues(reportSpacesDialogLogic)
    const disabledReason = pendingReportIds.includes(report.id) ? SPACE_MEMBERSHIP_PENDING_REASON : undefined

    return (
        <DropdownMenuItem
            disabledReason={disabledReason}
            onClick={() => openReportSpacesDialog(report, 'report_page')}
            data-attr="inbox-report-action-add-to-space"
        >
            <IconFolderOpen />
            Add to space…
        </DropdownMenuItem>
    )
}
