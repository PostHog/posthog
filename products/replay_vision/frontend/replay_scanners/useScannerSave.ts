import { useValues } from 'kea'
import { useState } from 'react'

import { readableErrorMessage } from 'lib/api-error'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { teamLogic } from 'scenes/teamLogic'

import { visionScannersPartialUpdate } from '../generated/api'
import type { ReplayScannerApi } from '../generated/api.schemas'
import { refreshVisionQuota } from '../logics/visionQuotaLogic'
import { saveScannerEnabled } from './saveScannerEnabled'

export interface ScannerSave {
    turnOn: () => Promise<void>
    turnOffFreeOnly: () => Promise<void>
    turnOnPaid: () => Promise<void>
    saving: boolean
}

export function useScannerSave(scannerId: string, onSaved: (saved: ReplayScannerApi) => void): ScannerSave {
    const { currentTeamId } = useValues(teamLogic)
    const [saving, setSaving] = useState(false)

    const run = async (save: (teamId: string) => Promise<ReplayScannerApi | null>, failure: string): Promise<void> => {
        if (!currentTeamId) {
            return
        }
        setSaving(true)
        try {
            const saved = await save(String(currentTeamId))
            if (saved) {
                refreshVisionQuota()
                onSaved(saved)
            }
        } catch (error) {
            const detail = readableErrorMessage(error)
            lemonToast.error(`${failure}${detail ? `: ${detail}` : ''}. Try again from its settings.`)
        } finally {
            setSaving(false)
        }
    }

    return {
        turnOn: () => run((teamId) => saveScannerEnabled(teamId, scannerId, true), "Couldn't turn on the scanner"),
        turnOffFreeOnly: () =>
            run(
                (teamId) => visionScannersPartialUpdate(teamId, scannerId, { free_only: false }),
                "Couldn't turn off free credits only"
            ),
        // Turning back on after free credits ran out means paying past them, so free-only mode goes first.
        turnOnPaid: () =>
            run(async (teamId) => {
                await visionScannersPartialUpdate(teamId, scannerId, { free_only: false })
                return saveScannerEnabled(teamId, scannerId, true)
            }, "Couldn't turn on the scanner"),
        saving,
    }
}
