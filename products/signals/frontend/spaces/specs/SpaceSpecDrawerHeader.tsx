import { IconChevronLeft, IconChevronRight, IconX } from '@posthog/icons'
import { Button, DrawerClose, DrawerHeader, DrawerTitle, Skeleton } from '@posthog/quill'

import type { SpaceSpecApi } from 'products/signals/frontend/generated/api.schemas'

import { SpecStateBadge } from './SpecStateBadge'

export interface SpaceSpecDrawerHeaderProps {
    spec: SpaceSpecApi | null
    resolving: boolean
    previousSpecId: string | null
    nextSpecId: string | null
    onOpenPrevious: () => void
    onOpenNext: () => void
}

export function SpaceSpecDrawerHeader({
    spec,
    resolving,
    previousSpecId,
    nextSpecId,
    onOpenPrevious,
    onOpenNext,
}: SpaceSpecDrawerHeaderProps): JSX.Element {
    return (
        <DrawerHeader className="shrink-0 gap-2 border-b border-border">
            <div className="flex items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2">
                    {spec ? (
                        <SpecStateBadge state={spec.state} />
                    ) : resolving ? (
                        <Skeleton className="h-5 w-16 rounded-full" />
                    ) : null}
                </div>
                <div className="flex shrink-0 items-center gap-1">
                    <Button
                        type="button"
                        size="icon-sm"
                        variant="default"
                        aria-label="Previous spec"
                        tooltip="Previous spec"
                        disabledReason={previousSpecId ? undefined : 'No previous spec in this view'}
                        onClick={onOpenPrevious}
                        data-attr="inbox-space-spec-drawer-prev"
                    >
                        <IconChevronLeft />
                    </Button>
                    <Button
                        type="button"
                        size="icon-sm"
                        variant="default"
                        aria-label="Next spec"
                        tooltip="Next spec"
                        disabledReason={nextSpecId ? undefined : 'No next spec in this view'}
                        onClick={onOpenNext}
                        data-attr="inbox-space-spec-drawer-next"
                    >
                        <IconChevronRight />
                    </Button>
                    <DrawerClose
                        data-attr="inbox-space-spec-drawer-close"
                        render={<Button type="button" size="icon-sm" aria-label="Close" tooltip="Close" />}
                    >
                        <IconX />
                    </DrawerClose>
                </div>
            </div>
            {spec ? (
                <DrawerTitle className="m-0 text-base font-semibold leading-snug break-words">{spec.title}</DrawerTitle>
            ) : resolving ? (
                <Skeleton className="h-6 w-3/4 rounded-md" />
            ) : (
                <DrawerTitle className="m-0 text-base font-semibold leading-snug">Spec</DrawerTitle>
            )}
        </DrawerHeader>
    )
}
