import { useActions, useValues } from 'kea'

import { pluralize } from 'lib/utils/strings'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'

import { getReplayVisionEditDisabledReason } from '../../utils/accessControl'
import { replayFiltersScannerLogic } from '../replayFiltersScannerLogic'
import type { ScannerHandoffFromFilters } from '../scannerHandoffFromFilters'
import type { ReplayScanner } from '../types'
import { eligibleFilterGroups } from './ScannerGoalOverview'

export const GOAL_PLACEHOLDER =
    'For example: Where do people give up before they pay?\nOr: Watch for errors and buttons that do nothing on the payment step.'

export interface ReplayFiltersScannerDraft {
    filterGroups: ReturnType<typeof eligibleFilterGroups>
    /** The parts of the filters a scanner cannot keep, as a phrase, or empty when it keeps them all. */
    notKept: string
    editDisabledReason: string | null
    draftDisabledReason: string | null
    draft: () => void
}

/** What the scanner form shows and does, shared by the LemonUI popover and the quill dialog. */
export function useReplayFiltersScannerDraft(handoff: ScannerHandoffFromFilters): ReplayFiltersScannerDraft {
    const { spendChoice, draftInputDisabledReason } = useValues(replayFiltersScannerLogic)
    const { draftWithAi, requestConsent } = useActions(replayFiltersScannerLogic)
    const { dataProcessingAccepted } = useValues(aiConsentLogic)

    const editDisabledReason = getReplayVisionEditDisabledReason()

    const filterGroups = handoff.narrowsSessions
        ? eligibleFilterGroups({
              query: handoff.query,
              scanner_config: {},
              experiment_targeting: handoff.experiment
                  ? { experiment_id: handoff.experiment.experimentId, variant: handoff.experiment.variantKey }
                  : null,
          } as unknown as ReplayScanner)
        : []
    // The date range is never kept either, but "new recordings only" already says so.
    const notKept = [
        ...(handoff.pinnedSessionCount > 0 ? [pluralize(handoff.pinnedSessionCount, 'pinned recording')] : []),
        ...(handoff.droppedCommentSearch ? ['the comment search'] : []),
    ].join(', ')

    return {
        filterGroups,
        notKept,
        editDisabledReason,
        draftDisabledReason: editDisabledReason ?? draftInputDisabledReason,
        draft: () => {
            if (dataProcessingAccepted) {
                draftWithAi(handoff)
            } else if (spendChoice.spend) {
                requestConsent(spendChoice.spend)
            }
        },
    }
}
