import { useActions, useValues } from 'kea'

import { useAttachedLogic } from 'lib/logic/scenes/useAttachedLogic'

import { notebookKernelInfoLogic } from './notebookKernelInfoLogic'
import { notebookLogic } from './notebookLogic'
import { notebookSettingsLogic } from './notebookSettingsLogic'

export const formatCores = (value: number): string => {
    const formatted = value % 1 === 0 ? value.toString() : value.toFixed(3).replace(/0+$/, '').replace(/\.$/, '')
    return `${formatted}x`
}

export const formatMemory = (value: number): string => {
    if (value < 1) {
        return `${Math.round(value * 1024)} MB`
    }
    return `${value} GB`
}

export const PRICE_TOOLTIP =
    'Billed for as long as the sandbox runs, whether or not a cell is running. Stop it to stop the charge.'
export const FREE_PRICE_TOOLTIP =
    'Your organization is not charged for this sandbox. The usual rate is shown crossed out.'

type KernelInfoLogic = ReturnType<typeof notebookKernelInfoLogic.build>

export type NotebookKernelInfoState = {
    values: KernelInfoLogic['values']
    actions: KernelInfoLogic['actions']
    closeKernelInfo: () => void
}

/** Mounts the kernel panel's logic once, for the dispatcher to hand to the LemonUI or quill panel. */
export function useNotebookKernelInfo(): NotebookKernelInfoState {
    const { shortId, isShared } = useValues(notebookLogic)
    const { setShowKernelInfo } = useActions(notebookSettingsLogic)
    const logic = notebookKernelInfoLogic({ shortId, isShared })
    useAttachedLogic(logic, notebookLogic)
    return {
        values: useValues(logic),
        actions: useActions(logic),
        closeKernelInfo: () => setShowKernelInfo(false),
    }
}
