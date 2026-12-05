import { useActions, useValues } from 'kea'

import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
} from '@posthog/quill'

import { scoutDisplayName } from '../../inbox/utils/scoutRunsWindow'
import type { SpaceId } from '../spaceTypes'
import { spaceScoutsLogic } from './spaceScoutsLogic'

export interface DetachScoutDialogProps {
    spaceId: SpaceId
}

export function DetachScoutDialog({ spaceId }: DetachScoutDialogProps): JSX.Element {
    const logic = spaceScoutsLogic({ spaceId })
    const { scoutPendingDetach, detachingScout, detachError } = useValues(logic)
    const { cancelDetachScout, confirmDetachScout } = useActions(logic)

    const scoutName = scoutPendingDetach ? scoutDisplayName(scoutPendingDetach) : 'this scout'

    return (
        <AlertDialog
            open={scoutPendingDetach !== null}
            onOpenChange={(open: boolean) => {
                if (!open && !detachingScout) {
                    cancelDetachScout()
                }
            }}
        >
            <AlertDialogContent className="max-w-md">
                <AlertDialogHeader>
                    <AlertDialogTitle>Remove {scoutName} from this space?</AlertDialogTitle>
                    <AlertDialogDescription>
                        This scout will stop using this space’s description, goals, and context. It will keep running
                        project-wide.
                    </AlertDialogDescription>
                </AlertDialogHeader>
                {detachError && (
                    <Callout tone="destructive" role="alert" data-attr="inbox-space-detach-scout-error">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>{detachError}</CalloutDescription>
                        </CalloutContent>
                    </Callout>
                )}
                <AlertDialogFooter>
                    <AlertDialogClose
                        render={
                            <Button
                                type="button"
                                variant="outline"
                                disabledReason={detachingScout ? 'Removing scout' : undefined}
                                data-attr="inbox-space-detach-scout-cancel"
                            />
                        }
                    >
                        Cancel
                    </AlertDialogClose>
                    <Button
                        type="button"
                        variant="destructive-outline"
                        loading={detachingScout}
                        onClick={() => confirmDetachScout()}
                        data-attr="inbox-space-detach-scout-confirm"
                    >
                        Remove from space
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
