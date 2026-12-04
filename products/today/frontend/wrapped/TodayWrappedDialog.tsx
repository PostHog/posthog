import { useActions, useValues } from 'kea'
import { useCallback, useRef } from 'react'

import {
    Button,
    Dialog,
    DialogContent,
    DialogDescription,
    DialogHeader,
    DialogTitle,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Spinner,
} from '@posthog/quill'

import { teamLogic } from 'scenes/teamLogic'

import { todayWrappedAudioRetrieve } from '../generated/api'
import { todayWrappedLogic } from './todayWrappedLogic'
import { TodayWrappedPlayer } from './TodayWrappedPlayer'

export function TodayWrappedDialog(): JSX.Element {
    const { isOpen, stage, script, wrapped, wrappedLoading } = useValues(todayWrappedLogic)
    const { closeWrapped, startWrapped, reportCompleted } = useActions(todayWrappedLogic)
    const { currentTeamId } = useValues(teamLogic)
    const progress = useRef(0)
    const loadClip = useCallback(
        (line: string): Promise<Blob> => todayWrappedAudioRetrieve(String(currentTeamId), { line }),
        [currentTeamId]
    )
    const year = wrapped?.year ?? ''

    return (
        <Dialog open={isOpen} onOpenChange={(open: boolean) => !open && closeWrapped(progress.current)}>
            {/* The player carries its own close button over the picture, so the dialog hides its own while it plays. */}
            <DialogContent
                className="sm:max-w-120"
                showCloseButton={stage !== 'ready'}
                data-attr="today-wrapped-dialog"
            >
                <DialogHeader>
                    <DialogTitle>Your {year} Wrapped</DialogTitle>
                    <DialogDescription>A walk through this project's year with Max.</DialogDescription>
                </DialogHeader>
                {stage === 'ready' && script ? (
                    <TodayWrappedPlayer
                        script={script}
                        loadClip={loadClip}
                        onProgress={(value) => (progress.current = value)}
                        onCompleted={reportCompleted}
                        onClose={() => closeWrapped(progress.current)}
                    />
                ) : (
                    <Empty>
                        {stage === 'failed' ? (
                            <>
                                <EmptyHeader>
                                    <EmptyTitle>Couldn't make your Wrapped</EmptyTitle>
                                    <EmptyDescription>
                                        Try again, and if it keeps happening contact support.
                                    </EmptyDescription>
                                </EmptyHeader>
                                <EmptyContent>
                                    <Button
                                        variant="primary"
                                        disabled={wrappedLoading}
                                        onClick={() => startWrapped()}
                                        data-attr="today-wrapped-retry"
                                    >
                                        Try again
                                    </Button>
                                </EmptyContent>
                            </>
                        ) : stage === 'empty' ? (
                            <EmptyHeader>
                                <EmptyTitle>Nothing to walk through yet</EmptyTitle>
                                <EmptyDescription>
                                    This project has no product data from {year}. Send some events and come back.
                                </EmptyDescription>
                            </EmptyHeader>
                        ) : (
                            <EmptyHeader>
                                <Spinner />
                                <EmptyTitle>Putting your year together…</EmptyTitle>
                                <EmptyDescription>
                                    This takes about a minute. You can close this and come back later.
                                </EmptyDescription>
                            </EmptyHeader>
                        )}
                    </Empty>
                )}
            </DialogContent>
        </Dialog>
    )
}
