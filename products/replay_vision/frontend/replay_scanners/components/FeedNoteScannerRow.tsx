import { useValues } from 'kea'
import { useState } from 'react'

import { LemonButton, Link } from '@posthog/lemon-ui'

import { cn } from 'lib/utils/css-classes'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import type { AccessControlLevel } from '~/types'

import { refreshVisionQuota } from '../../logics/visionQuotaLogic'
import { visionScannersListLogic } from '../../logics/visionScannersListLogic'
import { getReplayVisionEditDisabledReason } from '../../utils/accessControl'
import type { FeedNoteRow } from '../feedNoteRows'
import { saveScannerEnabled } from '../saveScannerEnabled'
import { FeedNoteBox } from './FeedNoteBox'
import { TONE_DOT } from './ScannerStatusLabel'

function TurnOnButton({ row }: { row: FeedNoteRow }): JSX.Element {
    const { currentTeamId } = useValues(teamLogic)
    const [saving, setSaving] = useState(false)
    return (
        <LemonButton
            type="secondary"
            size="small"
            className="w-28 shrink-0"
            center
            loading={saving}
            disabledReason={getReplayVisionEditDisabledReason(
                row.scanner.user_access_level as AccessControlLevel | null
            )}
            onClick={async () => {
                if (!currentTeamId) {
                    return
                }
                setSaving(true)
                try {
                    // Runs the consent or take-over step the scanner needs first, and resolves null when declined.
                    if (await saveScannerEnabled(String(currentTeamId), row.scanner.id, true)) {
                        refreshVisionQuota()
                        visionScannersListLogic.findMounted()?.actions.loadScanners()
                    }
                } finally {
                    setSaving(false)
                }
            }}
            data-attr="vision-feed-note-turn-on"
        >
            {row.action?.label}
        </LemonButton>
    )
}

export function FeedNoteScannerRow({ row }: { row: FeedNoteRow }): JSX.Element {
    return (
        <FeedNoteBox>
            <div className="flex min-w-0 flex-1 flex-col">
                <Link to={urls.replayVision(row.scanner.id)} className="truncate font-semibold text-primary">
                    {row.scanner.name || 'Untitled scanner'}
                </Link>
                <span className="flex min-w-0 items-center gap-1.5 text-xs text-secondary">
                    <span className={cn('size-2 shrink-0 rounded-full', TONE_DOT[row.tone])} aria-hidden />
                    <span className="truncate">{row.meta}</span>
                </span>
            </div>
            {row.action?.kind === 'turn-on' ? (
                <TurnOnButton row={row} />
            ) : row.action?.kind === 'link' ? (
                <LemonButton
                    type="secondary"
                    size="small"
                    className="w-28 shrink-0"
                    center
                    to={row.action.to}
                    data-attr="vision-feed-note-row-fix"
                >
                    {row.action.label}
                </LemonButton>
            ) : null}
        </FeedNoteBox>
    )
}
