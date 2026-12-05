import { useActions, useValues } from 'kea'

import { IconExternal } from '@posthog/icons'
import { Button, Drawer, DrawerBody, DrawerContent, DrawerFooter, useDirection } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SpaceSpecApi } from 'products/signals/frontend/generated/api.schemas'

import type { SpaceId } from '../spaceTypes'
import { spaceNotebookUrl } from '../spaceUrls'
import { SpaceSpecDrawerActions } from './SpaceSpecDrawerActions'
import { SpaceSpecDrawerBody } from './SpaceSpecDrawerBody'
import { SpaceSpecDrawerHeader } from './SpaceSpecDrawerHeader'
import { captureSpaceSpecNotebookOpened } from './spaceSpecsAnalytics'
import { spaceSpecsLogic } from './spaceSpecsLogic'
import { isSpecUpdating } from './specUtils'

export interface SpaceSpecDrawerProps {
    spaceId: SpaceId
}

export function SpaceSpecDrawer({ spaceId }: SpaceSpecDrawerProps): JSX.Element {
    const direction = useDirection()
    const logic = spaceSpecsLogic({ spaceId })
    const {
        selectedSpecId,
        selectedSpecSummary,
        currentSpecDetail,
        specDetailResolving,
        specDetailForbidden,
        isSelectedSpecNotFound,
        specDetailError,
        previousSpecId,
        nextSpecId,
        updatingSpecIds,
        actionError,
    } = useValues(logic)
    const { closeSpec, openPreviousSpec, openNextSpec, retrySpecDetail, transitionSpecState, copySpecPrompt } =
        useActions(logic)

    const spec: SpaceSpecApi | null = currentSpecDetail ?? selectedSpecSummary
    const updating = isSpecUpdating(updatingSpecIds, spec?.id)
    const swipeDirection = direction === 'rtl' ? 'left' : 'right'
    const footerDetail = currentSpecDetail && !specDetailForbidden && !isSelectedSpecNotFound ? currentSpecDetail : null

    return (
        <Drawer
            swipeDirection={swipeDirection}
            open={Boolean(selectedSpecId)}
            onOpenChange={(nextOpen) => {
                if (!nextOpen) {
                    closeSpec()
                }
            }}
        >
            <DrawerContent
                className="@container/spec-drawer w-full max-w-lg [&>:last-child]:flex-1"
                data-attr="inbox-space-spec-drawer"
                data-spec-id={selectedSpecId ?? undefined}
            >
                <SpaceSpecDrawerHeader
                    spec={spec}
                    resolving={specDetailResolving}
                    previousSpecId={previousSpecId}
                    nextSpecId={nextSpecId}
                    onOpenPrevious={openPreviousSpec}
                    onOpenNext={openNextSpec}
                />

                <DrawerBody>
                    <SpaceSpecDrawerBody
                        actionError={actionError}
                        resolving={specDetailResolving}
                        forbidden={specDetailForbidden}
                        notFound={isSelectedSpecNotFound}
                        detailError={specDetailError}
                        detail={currentSpecDetail}
                        onClose={closeSpec}
                        onRetry={retrySpecDetail}
                    />
                </DrawerBody>

                {footerDetail && (
                    <DrawerFooter className="shrink-0 flex-col-reverse gap-2 border-t border-border p-4 @min-[26rem]/spec-drawer:flex-row @min-[26rem]/spec-drawer:items-center @min-[26rem]/spec-drawer:justify-between">
                        <Button
                            variant="outline"
                            nativeButton={false}
                            render={
                                <LinkPrimitive
                                    to={spaceNotebookUrl(footerDetail.notebook_short_id)}
                                    onClick={() => captureSpaceSpecNotebookOpened(spaceId, footerDetail.id)}
                                />
                            }
                            data-attr="inbox-space-spec-open-notebook"
                        >
                            Open as notebook
                            <IconExternal />
                        </Button>
                        <SpaceSpecDrawerActions
                            spec={footerDetail}
                            updating={updating}
                            onTransitionState={transitionSpecState}
                            onCopyPrompt={copySpecPrompt}
                        />
                    </DrawerFooter>
                )}
            </DrawerContent>
        </Drawer>
    )
}
