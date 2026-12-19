import { useActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { lemonToast } from '@posthog/lemon-ui'
import { toast } from '@posthog/quill'

import { useKeyboardHotkeys } from 'lib/hooks/useKeyboardHotkeys'
import { isMac } from 'lib/utils/dom'
import { fullNameOrEmail } from 'lib/utils/strings'
import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import type { _UserApi } from 'products/signals/frontend/generated/api.schemas'

import { captureInboxReportAction } from '../../inboxAnalytics'
import { inboxBulkActionsLogic } from '../../logics/inboxBulkActionsLogic'
import { inboxReportDetailLogic } from '../../logics/inboxReportDetailLogic'
import { SignalReport } from '../../types'
import { requestReportClaim } from '../../utils/reportClaim'
import {
    ReportOwnerKind,
    claimKeyIntent,
    reportOwnerKind,
    reportOwnerLabel,
    suggestedOwnerName,
} from '../../utils/reportFacts'
import { QuillTakeOverReportDialog } from './QuillTakeOverReportDialog'
import { overlayOpen } from './reportShortcutGuards'

const IS_MAC = isMac()

/** Releases the claim from the toast. The toast outlives the report page, so the release must not need the page's logic. */
async function undoClaim(teamId: number, report: SignalReport, currentUserUuid: string | null): Promise<void> {
    const detail = inboxReportDetailLogic.findMounted({ reportId: report.id, report })
    if (detail) {
        detail.actions.setReportClaimed(false)
        return
    }
    captureInboxReportAction({ report, actionType: 'unclaim', surface: 'detail_pane' })
    const outcome = await requestReportClaim(String(teamId), report, false, { currentUserUuid })
    const bulkActions = inboxBulkActionsLogic.findMounted()
    if (!outcome.ok) {
        lemonToast.error(outcome.message)
        bulkActions?.actions.reportWriteFailed([report.id])
        return
    }
    bulkActions?.actions.reportClaimChanged(report.id, outcome.updated.assignee)
}

export interface QuillReportClaim {
    ownerKind: ReportOwnerKind
    ownerLabel: string
    holder: _UserApi | null
    claimedAt: string | null
    canClaim: boolean
    canUnclaim: boolean
    canTakeOver: boolean
    saving: boolean
    claim: () => void
    unclaim: () => void
    takeOver: () => void
    dialog: JSX.Element | null
}

export function useQuillReportClaim(report: SignalReport): QuillReportClaim {
    const logic = inboxReportDetailLogic({ reportId: report.id, report })
    const { reportClaimant, teammateClaimHolder, isReportClaimable, claimSaving, reportReviewers } = useValues(logic)
    const { setReportClaimed } = useActions(logic)
    const { user } = useValues(userLogic)
    const [confirmingTakeOver, setConfirmingTakeOver] = useState(false)
    const claimRequested = useRef(false)

    const ownerKind = reportOwnerKind(report, user?.uuid ?? null)
    // The server lets the responsible person release their agent's claim too.
    const canUnclaim = ownerKind === 'me' || ownerKind === 'my-agent'
    const canTakeOver = !!teammateClaimHolder
    const unclaim = (): void => setReportClaimed(false)
    const claim = (): void => {
        claimRequested.current = true
        setReportClaimed(true)
    }

    // The claim listener reports no result, so the toast waits for the report to show the user's claim.
    useEffect(() => {
        const teamId = teamLogic.values.currentTeamId
        if (ownerKind === 'me' && claimRequested.current && teamId) {
            claimRequested.current = false
            const userUuid = user?.uuid ?? null
            toast.success({
                title: 'You claimed this report',
                action: { label: 'Undo', onClick: () => void undoClaim(teamId, report, userUuid) },
            })
        }
    }, [ownerKind, report, user])

    useKeyboardHotkeys(
        {
            u: {
                action: (event) => {
                    const intent = overlayOpen()
                        ? null
                        : claimKeyIntent(event, IS_MAC, { canClaim: isReportClaimable, canUnclaim })
                    if (intent) {
                        // The chord replaces the browser's own view-source shortcut while the user holds the claim.
                        event.preventDefault()
                        ;(intent === 'claim' ? claim : unclaim)()
                    }
                },
                willHandleEvent: true,
            },
        },
        [canUnclaim, isReportClaimable, claimSaving]
    )

    return {
        ownerKind,
        ownerLabel: reportOwnerLabel(
            ownerKind,
            reportClaimant ? fullNameOrEmail(reportClaimant) : null,
            report.is_suggested_reviewer ? 'you' : suggestedOwnerName(reportReviewers)
        ),
        holder: reportClaimant,
        claimedAt: report.assignee?.claimed_at ?? null,
        canClaim: isReportClaimable,
        canUnclaim,
        canTakeOver,
        saving: claimSaving,
        claim,
        unclaim,
        takeOver: () => setConfirmingTakeOver(true),
        dialog:
            confirmingTakeOver && teammateClaimHolder ? (
                <QuillTakeOverReportDialog
                    holder={teammateClaimHolder}
                    holderIsAgent={report.assignee?.kind === 'agent'}
                    onClose={(confirmed) => {
                        setConfirmingTakeOver(false)
                        captureInboxReportAction({
                            report,
                            actionType: 'claim_dialog',
                            surface: 'detail_pane',
                            extra: { claim_step: 'take_over', starts_run: false, confirmed },
                        })
                        if (confirmed) {
                            setReportClaimed(true, true, report.assignee)
                        }
                    }}
                />
            ) : null,
    }
}
