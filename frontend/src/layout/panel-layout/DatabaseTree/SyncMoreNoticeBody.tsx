import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconX } from '@posthog/icons'
import { LemonBanner, LemonButton } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { panelLayoutLogic } from '../panelLayoutLogic'
import { syncMoreNoticeLogic } from './syncMoreNoticeLogic'

export interface SyncMoreNoticeBodyProps {
    onDismiss: () => void
    /** Shown when the project has no synced source, or when the check for one fails. */
    noSourcesNotice: JSX.Element
}

export const SyncMoreNoticeBody = ({ onDismiss, noSourcesNotice }: SyncMoreNoticeBodyProps): JSX.Element | null => {
    const { showLayoutPanel, clearActivePanelIdentifier } = useActions(panelLayoutLogic)
    const { hasSources, hasSourcesLoading } = useValues(syncMoreNoticeLogic)

    // Wait for the check so a project with sources never flashes the "no sources" message.
    if (hasSources === null && hasSourcesLoading) {
        return null
    }
    if (!hasSources) {
        return noSourcesNotice
    }

    return (
        <LemonBanner type="info" className="h-[265px] min-h-[auto] z-10">
            <div
                data-attr="sql-editor-source-no-tables-state"
                className="p-4 text-center flex flex-col justify-center items-center relative"
            >
                <LemonButton
                    type="tertiary"
                    size="small"
                    onClick={onDismiss}
                    className="absolute top-0 right-0"
                    icon={<IconX />}
                    aria-label="Dismiss"
                />
                <h4 className="mb-2">No tables to query yet</h4>
                <p className="text-muted mb-4 text-xs px-2 break-words">
                    Your connected sources have no synced tables yet. Check their sync status.
                </p>
                <LemonButton
                    type="primary"
                    onClick={() => {
                        showLayoutPanel(false)
                        clearActivePanelIdentifier()
                        router.actions.push(urls.sources())
                    }}
                    center
                    size="small"
                >
                    View sources
                </LemonButton>
            </div>
        </LemonBanner>
    )
}
