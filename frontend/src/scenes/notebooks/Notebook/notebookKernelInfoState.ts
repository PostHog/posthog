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

/** The kernel panel's state and handlers, shared by the LemonUI and quill panels. */
export function useNotebookKernelInfo(): {
    values: KernelInfoLogic['values']
    actions: KernelInfoLogic['actions']
    closeKernelInfo: () => void
    refresh: () => void
    startOrRestartKernel: () => void
    startActionLabel: string
    startActionInFlight: boolean
    showLoadingState: boolean
    isDockerKernel: boolean
    hasKernelInfoDetails: boolean
} {
    const { shortId, isShared } = useValues(notebookLogic)
    const { setShowKernelInfo } = useActions(notebookSettingsLogic)
    const logic = notebookKernelInfoLogic({ shortId, isShared })
    useAttachedLogic(logic, notebookLogic)
    const values = useValues(logic)
    const actions = useActions(logic)
    const { kernelInfo, isModalKernel, hasConfigChanges, selectedCpu, selectedMemory, idleTimeoutSeconds, isRunning } =
        values

    const startOrRestartKernel = (): void => {
        if (isModalKernel && hasConfigChanges && selectedCpu != null && selectedMemory != null) {
            actions.saveKernelConfig(
                {
                    cpu_cores: selectedCpu,
                    memory_gb: selectedMemory,
                    idle_timeout_seconds: idleTimeoutSeconds,
                },
                isRunning ? 'restart' : 'start'
            )
            return
        }
        if (isRunning) {
            actions.restartKernel()
            return
        }
        actions.startKernel()
    }

    return {
        values,
        actions,
        closeKernelInfo: () => setShowKernelInfo(false),
        refresh: () => {
            actions.loadKernelInfo()
            actions.loadComputeOptions()
        },
        startOrRestartKernel,
        startActionLabel: isRunning ? 'Restart' : 'Start',
        startActionInFlight:
            values.actionInFlight.start ||
            values.actionInFlight.restart ||
            values.actionInFlight.save ||
            values.isStarting,
        showLoadingState: values.kernelInfoLoading && !kernelInfo,
        isDockerKernel: kernelInfo?.backend === 'docker',
        hasKernelInfoDetails: !!(
            kernelInfo?.last_used_at ||
            kernelInfo?.kernel_id ||
            kernelInfo?.kernel_pid ||
            kernelInfo?.sandbox_id
        ),
    }
}
