import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Checkbox,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Skeleton,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import { SPACES_LABEL } from '../../inbox/types'
import { firstLine } from '../spaceErrors'
import type { SpaceId } from '../spaceTypes'
import { inboxSpacesUrl } from '../spaceUrls'

export interface ReportSpacesDialogBodyProps {
    spaces: SpaceApi[]
    spacesLoaded: boolean
    spacesLoading: boolean
    spacesResponseLoading: boolean
    spacesUnavailable: boolean
    selectedSpaceIds: SpaceId[]
    saving: boolean
    onToggleSpace: (spaceId: SpaceId) => void
    onRetry: () => void
    onClose: () => void
}

export function ReportSpacesDialogBody({
    spaces,
    spacesLoaded,
    spacesLoading,
    spacesResponseLoading,
    spacesUnavailable,
    selectedSpaceIds,
    saving,
    onToggleSpace,
    onRetry,
    onClose,
}: ReportSpacesDialogBodyProps): JSX.Element {
    const showLoading = (!spacesLoaded && !spacesUnavailable) || (spacesLoading && spaces.length === 0)
    if (showLoading) {
        return (
            <div className="flex flex-col gap-2" aria-busy="true" aria-label="Loading spaces">
                {[0, 1, 2].map((row) => (
                    <Skeleton key={row} className="h-10 w-full rounded-md" />
                ))}
            </div>
        )
    }

    if (spacesUnavailable && spaces.length === 0) {
        return (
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
                        onClick={onRetry}
                        data-attr="inbox-report-spaces-retry"
                    >
                        Try again
                    </Button>
                </EmptyContent>
            </Empty>
        )
    }

    if (spaces.length === 0) {
        return (
            <Empty className="py-6" data-attr="inbox-report-spaces-empty">
                <EmptyHeader>
                    <EmptyTitle>No spaces yet</EmptyTitle>
                    <EmptyDescription>Create a space first to organize reports by product area.</EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        type="button"
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={inboxSpacesUrl()} />}
                        onClick={onClose}
                        data-attr="inbox-report-spaces-go-to-spaces"
                    >
                        Go to spaces
                    </Button>
                </EmptyContent>
            </Empty>
        )
    }

    return (
        <>
            {spacesUnavailable && (
                <Callout tone="destructive" role="alert" data-attr="inbox-report-spaces-refresh-error">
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
                            onClick={onRetry}
                            data-attr="inbox-report-spaces-refresh-retry"
                        >
                            Try again
                        </Button>
                    </CalloutActions>
                </Callout>
            )}
            <div className="flex min-w-0 flex-col gap-1" role="group" aria-label={SPACES_LABEL}>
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
                                onCheckedChange={() => onToggleSpace(space.id)}
                                disabledReason={saving ? 'Saving spaces' : undefined}
                                data-attr="inbox-report-spaces-checkbox"
                            >
                                <span className="flex min-w-0 flex-col">
                                    <Text size="sm" weight="medium" render={<span />} className="block truncate">
                                        {space.name}
                                    </Text>
                                    {summary && (
                                        <Text size="xs" variant="muted" render={<span />} className="block truncate">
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
    )
}
